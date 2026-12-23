import assert from "node:assert/strict";

/** Keep real I/O waits from extending a poll's fake-time deadline. */
export async function withPausedPollClock(page, maxBudgetMs, run) {
  // A future target narrows the race to a stall longer than pauseAdvanceMs.
  // Retry only a stale target, charging elapsed time and the pause advance
  // against the original budget, including after a retry.
  const pauseAdvanceMs = Math.min(1_000, maxBudgetMs);
  const start = await page.evaluate(() => Date.now());
  let now = start;
  try {
    for (let retries = 0; ; retries += 1) {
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
  const onRequest = (request) => sent.add(request);
  page.on("request", onRequest);
  try {
    for (;;) {
      const response = page.waitForResponse((reply) => matches(reply.request()), { timeout: 5_000 });
      void response.catch(() => undefined);
      const answered = await withPausedPollClock(page, maxBudgetMs, async (advanced) => {
        while (getCount() === before && advanced < maxBudgetMs) {
          await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
          if (getCount() > before) break;
          const step = Math.min(tickMs, maxBudgetMs - advanced);
          await page.clock.fastForward(step);
          advanced += step;
        }
        // Fake time drives the timer, not real request/response delivery.
        // Let the armed response wait finish before checking the route counter.
        const settled = await response;
        // An event stream stays open, and Playwright never reports a cancelled one as finished.
        if (settled.request().headers().accept !== "text/event-stream") await settled.finished();
        return settled.request();
      });
      if (getCount() > before) return;
      assert.ok(!sent.has(answered), `Expected poll within ${maxBudgetMs}ms of fake time`);
      // This answered a poll sent before the call, not the next one. The page schedules the next
      // poll only after that answer, so its budget starts here (#3032).
      await page.evaluate(() => new Promise((resolve) => globalThis.setTimeout(resolve, 0)));
    }
  } finally {
    page.off("request", onRequest);
  }
}
