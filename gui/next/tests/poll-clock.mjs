import assert from "node:assert/strict";

/** Keep real I/O waits from extending a poll's fake-time deadline. */
export async function withPausedPollClock(page, maxBudgetMs, run, observe = () => {}) {
  // A future target narrows the race to a stall longer than pauseAdvanceMs.
  // Retry only a stale target, charging elapsed time and the pause advance
  // against the original budget, including after a retry.
  const pauseAdvanceMs = Math.min(1_000, maxBudgetMs / 2);
  const start = await page.evaluate(() => Date.now());
  let now = start;
  try {
    for (let retries = 0; ; retries += 1) {
      observe(now - start);
      const target = Math.min(now + pauseAdvanceMs, start + maxBudgetMs);
      try {
        await page.clock.pauseAt(target);
      } catch (error) {
        if (!/(?:^|: )Cannot fast-forward to the past$/.test(String(error)) || retries === 3) throw error;
        now = await page.evaluate(() => Date.now());
        if (now >= start + maxBudgetMs) throw error;
        continue;
      }
      return await run(target - start);
    }
  } finally {
    await page.clock.resume();
  }
}

const isEventStream = (request) => request.headers().accept === "text/event-stream";

/** Let the page act on what it has received. Its timers are paused, so this uses a message. */
const yieldToPage = (page) =>
  page.evaluate(
    () =>
      new Promise((resolve) => {
        const { port1, port2 } = new globalThis.MessageChannel();
        port1.onmessage = () => {
          port1.close();
          resolve();
        };
        port2.postMessage(null);
      })
  );

/**
 * Advance a paused clock until the page's next poll is counted and delivered.
 * `match` is a URL, a pattern or a request predicate.
 */
export async function advancePoll(page, getCount, match, expectedIntervalMs = 5_000) {
  const matches =
    typeof match === "function"
      ? match
      : (request) => (match instanceof RegExp ? match.test(request.url()) : request.url() === match);
  const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedIntervalMs / 2)));
  const before = getCount();
  const sent = new Set();
  const replies = [];
  const onRequest = (request) => matches(request) && sent.add(request);
  const onResponse = (reply) => matches(reply.request()) && replies.push(reply);
  let wakeFailedRequest;
  const onRequestFailed = (request) => {
    if (sent.delete(request)) wakeFailedRequest?.();
  };
  // Fake time drives the timer, not real request/response delivery. A failed
  // request has no response, so wake the loop to advance toward the next poll.
  const nextReply = async () => {
    const failed = new Promise((resolve) => {
      wakeFailedRequest = resolve;
    });
    try {
      await Promise.race([page.waitForResponse((reply) => matches(reply.request()), { timeout: 5_000 }), failed]);
    } finally {
      wakeFailedRequest = undefined;
    }
  };
  // An event stream stays open, and Playwright never reports a cancelled one as finished.
  const delivered = (reply) => (isEventStream(reply.request()) ? undefined : reply.finished());
  page.on("request", onRequest);
  page.on("response", onResponse);
  page.on("requestfailed", onRequestFailed);
  let lastQuiet = 0; // The latest fake time at which no unread reply had arrived.
  try {
    await withPausedPollClock(
      page,
      maxBudgetMs,
      async (initialAdvance) => {
        let advanced = initialAdvance;
        let deadline = maxBudgetMs;
        let read = 0;
        for (;;) {
          await yieldToPage(page);
          if (read < replies.length) {
            const reply = replies[read++];
            await delivered(reply);
            if (sent.delete(reply.request())) {
              if (getCount() > before) return;
              if (isEventStream(reply.request())) continue;
              assert.fail(`Expected poll within ${maxBudgetMs}ms of fake time`);
            }
            if (isEventStream(reply.request())) continue;
            // This answers a poll sent before the call. The page schedules the next poll only
            // after that answer, so the budget runs from the earliest it could arrive (#3032).
            deadline = lastQuiet + maxBudgetMs;
            continue;
          }
          lastQuiet = advanced;
          if (advanced >= deadline || sent.size > 0) {
            await nextReply();
          } else {
            const step = Math.min(tickMs, deadline - advanced);
            await page.clock.fastForward(step);
            advanced += step;
          }
        }
      },
      (observedAdvance) => {
        if (!replies.length) lastQuiet = observedAdvance;
      }
    );
  } finally {
    page.off("request", onRequest);
    page.off("response", onResponse);
    page.off("requestfailed", onRequestFailed);
  }
}
