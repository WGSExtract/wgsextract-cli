import assert from "node:assert/strict";
import test from "node:test";
import {
  createDebouncedRefresh,
  REFRESH_DEBOUNCE_MS,
  RETRY_DELAYS_MS,
  retryDelayMs,
  startPreflightRetry,
  type AttemptOutcome,
  type TimerApi,
} from "../src/guided/preflight-retry.ts";
import { createControlledTimers, expectFulfilled, exploreSchedules } from "./schedule.ts";

interface ScheduledTask {
  id: number;
  delayMs: number;
  callback: () => void;
  cleared: boolean;
}

function createFakeTimers() {
  let nextId = 1;
  const tasks: ScheduledTask[] = [];
  const api: TimerApi = {
    setTimeout(callback, ms) {
      const task: ScheduledTask = { id: nextId++, delayMs: ms, callback, cleared: false };
      tasks.push(task);
      return task.id as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout(id) {
      const task = tasks.find((item) => item.id === (id as unknown as number));
      if (task) task.cleared = true;
    },
  };
  return {
    api,
    tasks,
    pending() {
      return tasks.filter((item) => !item.cleared);
    },
    async runNext() {
      const next = tasks.find((item) => !item.cleared);
      assert.ok(next, "expected a pending timer");
      next.cleared = true;
      next.callback();
      await Promise.resolve();
      await Promise.resolve();
    },
  };
}

test("#2285: retryDelayMs follows 2s, 5s, 15s, then 30s capped schedule", () => {
  assert.deepEqual(RETRY_DELAYS_MS, [2_000, 5_000, 15_000, 30_000]);
  assert.deepEqual(
    [0, 1, 2, 3, 4, 5].map((attempt) => retryDelayMs(attempt)),
    [2_000, 5_000, 15_000, 30_000, 30_000, 30_000]
  );
});

test("#2285: startPreflightRetry backs off on unavailable failures and stops on success", async () => {
  const timers = createFakeTimers();
  const outcomes: AttemptOutcome[] = [
    "unavailable",
    "unavailable",
    "unavailable",
    "unavailable",
    "unavailable",
    "checked",
  ];
  let calls = 0;

  const handle = startPreflightRetry({
    initialDelayMs: 250,
    timers: timers.api,
    isVisible: () => true,
    attempt() {
      const outcome = outcomes[calls] ?? "checked";
      calls += 1;
      return Promise.resolve(outcome);
    },
  });

  // Initial debounce before first check.
  assert.deepEqual(
    timers.pending().map((task) => task.delayMs),
    [250]
  );
  await timers.runNext();
  assert.equal(calls, 1);
  assert.equal(await handle.first, "unavailable");

  // 5 transient failures schedule 2s, 5s, 15s, 30s, 30s retries; 6th attempt succeeds and stops.
  const observedDelays: number[] = [];
  for (let step = 0; step < 5; step += 1) {
    const pending = timers.pending();
    const [next] = pending;
    assert.equal(pending.length, 1);
    assert.ok(next);
    observedDelays.push(next.delayMs);
    await timers.runNext();
  }
  assert.deepEqual(observedDelays, [2_000, 5_000, 15_000, 30_000, 30_000]);
  assert.equal(calls, 6);
  assert.equal(timers.pending().length, 0);
});

test("#2285: startPreflightRetry stops on input change (cancel) and never retries 4xx rejections", async () => {
  const timers = createFakeTimers();
  let calls = 0;

  const rejected = startPreflightRetry({
    timers: timers.api,
    isVisible: () => true,
    attempt() {
      calls += 1;
      return Promise.resolve("rejected");
    },
  });
  assert.equal(await rejected.first, "rejected");
  assert.equal(calls, 1);
  assert.equal(timers.pending().length, 0);

  // Cancel while retry timer is pending (simulating input change).
  let secondCalls = 0;
  let abortedSignal: AbortSignal | undefined;
  const run = startPreflightRetry({
    timers: timers.api,
    isVisible: () => true,
    attempt(signal) {
      abortedSignal = signal;
      secondCalls += 1;
      return Promise.resolve("unavailable");
    },
  });
  assert.equal(await run.first, "unavailable");
  assert.equal(secondCalls, 1);
  assert.deepEqual(
    timers.pending().map((task) => task.delayMs),
    [2_000]
  );

  run.cancel();
  assert.equal(abortedSignal?.aborted, true);
  assert.equal(timers.pending().length, 0);

  // Cancel while an attempt is still in-flight prevents scheduling a retry.
  let resolveInFlight!: (outcome: AttemptOutcome) => void;
  const inFlight = startPreflightRetry({
    timers: timers.api,
    isVisible: () => true,
    attempt() {
      return new Promise<AttemptOutcome>((resolve) => {
        resolveInFlight = resolve;
      });
    },
  });
  inFlight.cancel();
  resolveInFlight("unavailable");
  assert.equal(await inFlight.first, "aborted");
  await Promise.resolve();
  assert.equal(timers.pending().length, 0);
});

test("#2285: startPreflightRetry does not retry while the page is hidden", async () => {
  const timers = createFakeTimers();
  let visible = true;
  let calls = 0;

  const handle = startPreflightRetry({
    timers: timers.api,
    isVisible: () => visible,
    attempt() {
      calls += 1;
      return Promise.resolve("unavailable");
    },
  });
  assert.equal(await handle.first, "unavailable");
  assert.equal(calls, 1);
  assert.equal(timers.pending().length, 1);

  // Page becomes hidden before the retry fires: no request and no further timers.
  visible = false;
  await timers.runNext();
  assert.equal(calls, 1);
  assert.equal(timers.pending().length, 0);

  // Failure occurring while already hidden schedules nothing.
  const hiddenRun = startPreflightRetry({
    timers: timers.api,
    isVisible: () => false,
    attempt() {
      calls += 1;
      return Promise.resolve("unavailable");
    },
  });
  assert.equal(await hiddenRun.first, "unavailable");
  assert.equal(calls, 2);
  assert.equal(timers.pending().length, 0);
});

test("#2285: createDebouncedRefresh refreshes on focus and coalesces visibilitychange + focus", async () => {
  const timers = createFakeTimers();
  let visible = true;
  let refreshes = 0;
  const refresh = createDebouncedRefresh({
    onRefresh: () => {
      refreshes += 1;
    },
    isVisible: () => visible,
    timers: timers.api,
  });

  // Back-to-back visibilitychange + focus fire only once.
  refresh.trigger();
  refresh.trigger();
  assert.deepEqual(
    timers.pending().map((task) => task.delayMs),
    [REFRESH_DEBOUNCE_MS]
  );
  await timers.runNext();
  assert.equal(refreshes, 1);

  // Standalone focus triggers a refresh.
  refresh.trigger();
  await timers.runNext();
  assert.equal(refreshes, 2);

  // Hidden page suppresses refresh, and cancel clears pending refreshes.
  refresh.trigger();
  refresh.cancel();
  assert.equal(timers.pending().length, 0);
  visible = false;
  refresh.trigger();
  assert.equal(timers.pending().length, 0);
  assert.equal(refreshes, 2);
});

test("#2285/#2376: startPreflightRetry interleaves in-flight attempt, visibility change, retry timer, and cancel without leaks", async () => {
  const schedules = await exploreSchedules(({ hold }) => {
    const timers = createControlledTimers();
    let visible = true;
    let calls = 0;
    let activeCalls = 0;
    let maxActive = 0;
    let cancelled = false;
    let startedAfterCancel = false;
    let startedWhileHidden = false;

    const handle = startPreflightRetry({
      timers: timers.api,
      isVisible: () => visible,
      async attempt(signal) {
        if (cancelled) startedAfterCancel = true;
        if (!visible && calls > 0) startedWhileHidden = true;
        const n = ++calls;
        activeCalls += 1;
        maxActive = Math.max(maxActive, activeCalls);
        try {
          await hold(`attempt:${n}`);
          if (signal.aborted) return "aborted";
          return n === 1 ? "unavailable" : "checked";
        } finally {
          activeCalls -= 1;
        }
      },
    });

    return {
      operations: {
        waitFirst: () => handle.first,
        hideAndTick: () => {
          visible = false;
          timers.fireAll();
        },
        cancel: () => {
          cancelled = true;
          handle.cancel();
        },
      },
      check(outcomes, trace) {
        const firstOutcome = expectFulfilled(outcomes.waitFirst);
        assert.equal(maxActive, 1, "at most one preflight attempt may be in flight");
        assert.equal(startedAfterCancel, false, "cancel must block any new preflight attempt");
        assert.equal(startedWhileHidden, false, "hidden page must never launch a retry attempt");
        assert.equal(timers.pending().length, 0, "cancel must leave no pending retry timer");
        if (trace.indexOf("cancel:start") < trace.indexOf("attempt:1")) {
          assert.equal(firstOutcome, "aborted");
        }
      },
    };
  });
  assert.ok(schedules > 1);
});
