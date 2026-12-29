import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers";
import { advancePoll, withPausedPollClock } from "./poll-clock.mjs";

const pastTarget = () => new Error("clock.pauseAt: Error: Cannot fast-forward to the past");

function clockPage(times, errors = []) {
  const targets = [];
  let resumed = 0;
  return {
    targets,
    get resumed() {
      return resumed;
    },
    async evaluate(_callback, advance = 0) {
      assert.ok(times.length, "Unexpected clock read");
      return times.shift() + advance;
    },
    clock: {
      async pauseAt(target) {
        targets.push(target);
        const error = errors.shift();
        if (error) throw error;
      },
      async resume() {
        resumed += 1;
      },
    },
  };
}

test("withPausedPollClock charges the initial pause advance", async () => {
  const page = clockPage([10_000]);
  assert.equal(await withPausedPollClock(page, 6_000, async (advanced) => advanced), 1_000);
  assert.deepEqual(page.targets, [11_000]);
  assert.equal(page.resumed, 1);
});

test("withPausedPollClock retries three stale targets and charges all elapsed time", async () => {
  const page = clockPage([10_000, 11_100, 12_200, 13_300], [pastTarget(), pastTarget(), pastTarget()]);
  assert.equal(await withPausedPollClock(page, 6_000, async (advanced) => advanced), 4_300);
  assert.deepEqual(page.targets, [11_000, 12_100, 13_200, 14_300]);
  assert.equal(page.resumed, 1);
});

test("withPausedPollClock caps a retry advance at the original budget", async () => {
  const page = clockPage([10_000, 15_500], [pastTarget()]);
  assert.equal(await withPausedPollClock(page, 6_000, async (advanced) => advanced), 6_000);
  assert.deepEqual(page.targets, [11_000, 16_000]);
  assert.equal(page.resumed, 1);
});

test("withPausedPollClock rejects a stall that exhausts the original budget", async () => {
  const error = pastTarget();
  const page = clockPage([10_000, 16_000], [error]);
  await assert.rejects(
    withPausedPollClock(page, 6_000, async () => assert.fail("Budget exhausted")),
    error
  );
  assert.deepEqual(page.targets, [11_000]);
  assert.equal(page.resumed, 1);
});

test("withPausedPollClock stops after three retries", async () => {
  const error = pastTarget();
  const page = clockPage([10_000, 11_100, 12_200, 13_300], [error, error, error, error]);
  await assert.rejects(
    withPausedPollClock(page, 6_000, async () => assert.fail("Pause failed")),
    error
  );
  assert.equal(page.targets.length, 4);
  assert.equal(page.resumed, 1);
});

test("withPausedPollClock rethrows every other pause error without retrying", async () => {
  for (const message of ["Target page closed", "Cannot fast-forward to the past: unrelated failure"]) {
    const error = new Error(message);
    const page = clockPage([10_000], [error]);
    await assert.rejects(
      withPausedPollClock(page, 6_000, async () => assert.fail("Pause failed")),
      error
    );
    assert.deepEqual(page.targets, [11_000]);
    assert.equal(page.resumed, 1);
  }
});

test("withPausedPollClock resumes after the poll fails", async () => {
  const error = new Error("Poll failed");
  const page = clockPage([10_000]);
  await assert.rejects(
    withPausedPollClock(page, 6_000, async () => {
      throw error;
    }),
    error
  );
  assert.equal(page.resumed, 1);
});

/** An in-memory page whose poll was sent before the call; the next one follows `intervalMs` after its answer. */
function pollingPage(
  intervalMs,
  { answerAt = 1_000, countOldAnswer = false, firstPauseAt, priorPoll = true, delayedCount = false, interruption } = {}
) {
  const url = "http://127.0.0.1/poll";
  const listeners = { request: new Set(), response: new Set(), requestfailed: new Set() };
  const waiters = new Set();
  const state = { reads: priorPoll ? 1 : 0, delivered: 0, now: 0 };
  const emit = (event, value) => [...listeners[event]].forEach((listener) => listener(value));
  const request = () => ({ url: () => url, headers: () => ({}) });
  let due = priorPoll ? Infinity : intervalMs;
  const answer = (sent) => {
    const reply = {
      request: () => sent,
      finished: async () => {
        await new Promise((resolve) => setImmediate(resolve));
        state.delivered += 1;
      },
    };
    emit("response", reply);
    for (const waiter of [...waiters]) waiter(reply);
  };
  const old = request();
  let oldAnswered = !priorPoll;
  let interrupted = false;
  const moveTo = (target) => {
    state.now = target;
    if (interruption && !interrupted) {
      interrupted = true;
      const pending = {
        url: () => url,
        headers: () => (interruption === "stream" ? { accept: "text/event-stream" } : {}),
      };
      emit("request", pending);
      if (interruption === "stream") {
        answer(pending);
      } else {
        // Fail after the helper has started waiting for real I/O.
        setImmediate(() => emit("requestfailed", pending));
      }
    }
    if (!oldAnswered && target >= answerAt) {
      oldAnswered = true;
      due = target + intervalMs;
      if (countOldAnswer) state.reads += 1;
      answer(old);
    }
    if (target >= due) {
      due = priorPoll ? Infinity : due + intervalMs;
      const next = request();
      emit("request", next);
      if (!delayedCount) state.reads += 1;
      setImmediate(() => {
        if (delayedCount) state.reads += 1;
        answer(next);
      });
    }
  };
  const page = {
    on: (event, listener) => listeners[event].add(listener),
    off: (event, listener) => listeners[event].delete(listener),
    evaluate: async () => state.now,
    waitForResponse: (matches) =>
      new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("Timeout 5000ms exceeded")), 50);
        const waiter = (reply) => {
          if (!matches(reply)) return;
          clearTimeout(timer);
          waiters.delete(waiter);
          resolve(reply);
        };
        waiters.add(waiter);
      }),
    clock: {
      pauseAt: async (target) => {
        if (state.now === 0 && firstPauseAt !== undefined) {
          moveTo(firstPauseAt);
          throw pastTarget();
        }
        moveTo(target);
      },
      fastForward: async (step) => {
        if (delayedCount && state.now >= intervalMs && state.reads === 0)
          assert.fail("Advanced fake time while server delivery was pending");
        moveTo(state.now + step);
      },
      resume: async () => {},
    },
  };
  return { page, state, url, listeners };
}

test("#3039: a counted poll with a delayed reply stops the clock at the request", async () => {
  for (const intervalMs of [1_000, 5_000]) {
    const { page, state, url } = pollingPage(intervalMs, { priorPoll: false });
    await advancePoll(page, () => state.reads, url);
    assert.deepEqual(state, { reads: 1, delivered: 1, now: intervalMs });
  }
});

test("#3039: advancePoll ignores a delayed count for a request sent before the call", async () => {
  const { page, state, url } = pollingPage(5_000, { countOldAnswer: true });
  await advancePoll(page, () => state.reads, url);
  assert.deepEqual([state.reads, state.delivered], [3, 2]);
});

test("#3039: a retried pause leaves one interval for a poll after an earlier answer", async () => {
  const { page, state, url } = pollingPage(5_000, { firstPauseAt: 1_100, answerAt: 2_100 });
  const waitForResponse = page.waitForResponse;
  page.waitForResponse = (matches) => {
    assert.ok(state.now >= 7_100, `stopped advancing the clock at ${state.now}ms before the poll at 7100ms`);
    return waitForResponse(matches);
  };
  await advancePoll(page, () => state.reads, url);
  assert.deepEqual([state.reads, state.delivered], [2, 2]);
});

test("#3032: advancePoll finds the poll after a late answer and waits for its own delivery", async () => {
  for (const answerAt of [1_000, 3_500, 6_000]) {
    const { page, state, url } = pollingPage(5_000, { answerAt });
    await advancePoll(page, () => state.reads, url);
    assert.deepEqual([state.reads, state.delivered], [2, 2], `old answer at ${answerAt}ms`);
  }
});

test("#3032: an answer to an earlier poll never excuses an over-budget interval", async () => {
  for (const answerAt of [1_000, 3_500, 6_000]) {
    for (const intervalMs of [6_100, 8_000]) {
      const { page, state, url } = pollingPage(intervalMs, { answerAt });
      await assert.rejects(
        advancePoll(page, () => state.reads, url),
        /Timeout 5000ms exceeded/,
        `${intervalMs}ms interval, old answer at ${answerAt}ms`
      );
      assert.equal(state.reads, 1);
    }
  }
});

test("#2294: advancePoll waits for a sent request before its server-side counter changes", async () => {
  const { page, state, url } = pollingPage(3_000, { priorPoll: false, delayedCount: true });
  await advancePoll(page, () => state.reads, url, 3_000);
  assert.deepEqual(state, { reads: 1, delivered: 1, now: 3_000 });
});

for (const interruption of ["stream", "failure"]) {
  test(`#2294: advancePoll keeps advancing after an uncounted ${interruption}`, async () => {
    const { page, state, url, listeners } = pollingPage(5_000, { priorPoll: false, interruption });
    await advancePoll(page, () => state.reads, url);
    assert.deepEqual(state, { reads: 1, delivered: 1, now: 5_000 });
    for (const callbacks of Object.values(listeners)) assert.equal(callbacks.size, 0);
  });
}
