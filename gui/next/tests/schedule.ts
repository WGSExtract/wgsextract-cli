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
  const tasks: { id: number; delayMs: number; callback: () => void; cleared: boolean }[] = [];
  const delays: number[] = [];

  const api: TimerApi = {
    setTimeout(callback, ms) {
      const delayMs = Number(ms ?? 0);
      const id = nextId++;
      delays.push(delayMs);
      tasks.push({ id, delayMs, callback, cleared: false });
      return id as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout(id) {
      const numeric = id as unknown as number;
      const task = tasks.find((entry) => entry.id === numeric);
      if (task) task.cleared = true;
    },
  };

  const fireNext = () => {
    const next = tasks.find((entry) => !entry.cleared);
    if (!next) return false;
    next.cleared = true;
    next.callback();
    return true;
  };

  return {
    api,
    delays,
    pending: () =>
      tasks.filter((entry) => !entry.cleared).map(({ id, delayMs, cleared }) => ({ id, delayMs, cleared })),
    fireNext,
    fireAll() {
      let fired = 0;
      while (fireNext()) fired += 1;
      return fired;
    },
    clearAll() {
      for (const task of tasks) task.cleared = true;
      tasks.length = 0;
      delays.length = 0;
    },
  };
}

/** Installs `createControlledTimers()` onto `globalThis.setTimeout`/`clearTimeout` with automatic restore. */
export function installControlledTimers(t: test.TestContext): ControlledTimers {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const timers = createControlledTimers();
  globalThis.setTimeout = ((callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]) =>
    timers.api.setTimeout(() => callback(...args), Number(delay ?? 0))) as typeof setTimeout;
  globalThis.clearTimeout = ((id?: ReturnType<typeof setTimeout>) => {
    timers.api.clearTimeout(id);
  }) as typeof clearTimeout;
  t.after(() => {
    timers.clearAll();
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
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
