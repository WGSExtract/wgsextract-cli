import assert from "node:assert/strict";
import type test from "node:test";
import {
  exploreSchedules,
  type Hold,
  type ScheduleOptions,
  type ScheduleOutcome,
  type ScheduleScenario,
} from "../../app/tests/support/schedule.mjs";
import type { TimerApi } from "../src/guided/preflight-retry.ts";

export { exploreSchedules, type Hold, type ScheduleOptions, type ScheduleOutcome, type ScheduleScenario };

/** Asserts that an operation outcome fulfilled and returns its value. */
export function expectFulfilled<V = unknown>(outcome: ScheduleOutcome | undefined, message?: string): V {
  assert.ok(outcome, message ?? "expected operation outcome");
  assert.equal(outcome.status, "fulfilled", message);
  return outcome.value as V;
}

/** Asserts that an operation outcome rejected and returns its rejection reason. */
export function expectRejected(outcome: ScheduleOutcome<unknown> | undefined, message?: string): unknown {
  assert.ok(outcome, message ?? "expected operation outcome");
  assert.equal(outcome.status, "rejected", message);
  return outcome.reason;
}

export interface ControlledTimerTask {
  readonly id: number;
  readonly delayMs: number;
  readonly cleared: boolean;
}

export interface ControlledTimers {
  readonly api: TimerApi;
  readonly delays: number[];
  setInterval(callback: () => void, ms?: number): ReturnType<typeof setInterval>;
  clearInterval(id?: ReturnType<typeof setInterval>): void;
  pending(): ControlledTimerTask[];
  fireNext(): boolean;
  fireAll(): number;
  clearAll(): void;
}

/**
 * Zero-sleep manual timer queue for deterministic `exploreSchedules` tests (#2294).
 * Real `setTimeout` timers are invisible to `exploreSchedules`'s idle detector; firing
 * queued callbacks explicitly from an operation lets every timer/response ordering run
 * without wall-clock sleeps.
 */
export function createControlledTimers(): ControlledTimers {
  let nextId = 1;
  const tasks: { id: number; delayMs: number; callback: () => void; cleared: boolean; interval: boolean }[] = [];
  const delays: number[] = [];

  const enqueue = (callback: () => void, ms: number | undefined, interval: boolean) => {
    const delayMs = Number(ms ?? 0);
    const id = nextId++;
    delays.push(delayMs);
    tasks.push({ id, delayMs, callback, cleared: false, interval });
    return id;
  };

  const clearById = (id: unknown) => {
    const numeric = id as number;
    const task = tasks.find((entry) => entry.id === numeric);
    if (task) task.cleared = true;
  };

  const api: TimerApi = {
    setTimeout(callback, ms) {
      return enqueue(callback, ms, false) as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout(id) {
      clearById(id);
    },
  };

  const setIntervalControlled = (callback: () => void, ms?: number) =>
    enqueue(callback, ms, true) as unknown as ReturnType<typeof setInterval>;

  const clearIntervalControlled = (id?: ReturnType<typeof setInterval>) => {
    clearById(id);
  };

  const fireNext = () => {
    const index = tasks.findIndex((entry) => !entry.cleared);
    if (index === -1) return false;
    const next = tasks[index];
    if (!next) return false;
    if (next.interval) {
      tasks.splice(index, 1);
      tasks.push(next);
      next.callback();
    } else {
      next.cleared = true;
      next.callback();
    }
    return true;
  };

  return {
    api,
    delays,
    setInterval: setIntervalControlled,
    clearInterval: clearIntervalControlled,
    pending: () =>
      tasks.filter((entry) => !entry.cleared).map(({ id, delayMs, cleared }) => ({ id, delayMs, cleared })),
    fireNext,
    fireAll() {
      let fired = 0;
      const seenIntervals = new Set<number>();
      while (true) {
        const index = tasks.findIndex((entry) => !entry.cleared && (!entry.interval || !seenIntervals.has(entry.id)));
        if (index === -1) break;
        const next = tasks[index];
        if (!next) break;
        if (next.interval) {
          seenIntervals.add(next.id);
          tasks.splice(index, 1);
          tasks.push(next);
        } else {
          next.cleared = true;
        }
        next.callback();
        fired += 1;
      }
      return fired;
    },
    clearAll() {
      for (const task of tasks) task.cleared = true;
      tasks.length = 0;
      delays.length = 0;
    },
  };
}

/** Installs `createControlledTimers()` onto `globalThis.setTimeout`/`clearTimeout` and `setInterval`/`clearInterval` with automatic restore. */
export function installControlledTimers(t: test.TestContext): ControlledTimers {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const originalSetInterval = globalThis.setInterval;
  const originalClearInterval = globalThis.clearInterval;
  const timers = createControlledTimers();
  globalThis.setTimeout = ((callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]) =>
    timers.api.setTimeout(() => callback(...args), Number(delay ?? 0))) as typeof setTimeout;
  globalThis.clearTimeout = ((id?: ReturnType<typeof setTimeout>) => {
    timers.api.clearTimeout(id);
  }) as typeof clearTimeout;
  globalThis.setInterval = ((callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]) =>
    timers.setInterval(() => callback(...args), Number(delay ?? 0))) as typeof setInterval;
  globalThis.clearInterval = ((id?: ReturnType<typeof setInterval>) => {
    timers.clearInterval(id);
  }) as typeof clearInterval;
  t.after(() => {
    timers.clearAll();
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
    globalThis.setInterval = originalSetInterval;
    globalThis.clearInterval = originalClearInterval;
  });
  return timers;
}

/** Installs desktop browser globals (`window`, `document`, `location`, `fetch`) for a test and restores them on teardown. */
export function installDesktopGlobals(
  t: test.TestContext,
  getFetch: () => typeof globalThis.fetch,
  initialToken = "test-token"
): { setToken: (token: string) => void } {
  const prevFetch = globalThis.fetch;
  const prevWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const prevLocation = Object.getOwnPropertyDescriptor(globalThis, "location");

  const win = { __GFC_API_TOKEN__: initialToken };
  globalThis.fetch = (...args) => getFetch()(...args);
  Object.defineProperty(globalThis, "window", { configurable: true, value: win });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: { querySelector: () => null },
  });
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: new URL("http://127.0.0.1:4173/"),
  });

  t.after(() => {
    globalThis.fetch = prevFetch;
    if (prevWindow) Object.defineProperty(globalThis, "window", prevWindow);
    else Reflect.deleteProperty(globalThis, "window");
    if (prevDocument) Object.defineProperty(globalThis, "document", prevDocument);
    else Reflect.deleteProperty(globalThis, "document");
    if (prevLocation) Object.defineProperty(globalThis, "location", prevLocation);
    else Reflect.deleteProperty(globalThis, "location");
  });

  return {
    setToken(token: string) {
      win.__GFC_API_TOKEN__ = token;
    },
  };
}
