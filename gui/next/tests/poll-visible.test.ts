import assert from "node:assert/strict";
import test from "node:test";
import { isDocumentHidden, pollWhileVisible, tickWhileVisible } from "../src/poll-visible.ts";
import { installControlledTimers } from "./schedule.ts";

function installVisibilityDocument(t: test.TestContext, initiallyHidden = false) {
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const listeners = new Set<() => void>();
  let hidden = initiallyHidden;
  (globalThis as Record<string, unknown>).document = {
    get hidden() {
      return hidden;
    },
    addEventListener(event: string, listener: () => void) {
      if (event === "visibilitychange") listeners.add(listener);
    },
    removeEventListener(event: string, listener: () => void) {
      if (event === "visibilitychange") listeners.delete(listener);
    },
  };
  t.after(() => {
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
  });
  return {
    setHidden(next: boolean) {
      hidden = next;
      for (const listener of [...listeners]) listener();
    },
    listenerCount: () => listeners.size,
  };
}

test("#2785: pollWhileVisible pauses while hidden, refreshes immediately on return, and stops cleanly", async (t) => {
  const timers = installControlledTimers(t);
  const visibility = installVisibilityDocument(t, false);

  let runs = 0;
  const stop = pollWhileVisible(() => {
    runs += 1;
    return runs === 1 ? 500 : 1_000;
  }, 500);
  t.after(() => stop());

  // Immediate first run schedules a 500ms follow-up.
  await Promise.resolve();
  assert.equal(runs, 1);
  assert.equal(isDocumentHidden(), false);
  assert.equal(timers.pending().length, 1);

  // Hiding clears the pending timer and prevents polling while hidden.
  visibility.setHidden(true);
  assert.equal(isDocumentHidden(), true);
  assert.equal(timers.pending().length, 0);
  timers.fireAll();
  await Promise.resolve();
  assert.equal(runs, 1);

  // Returning to visible triggers an immediate refresh and schedules the next interval.
  visibility.setHidden(false);
  await Promise.resolve();
  assert.equal(runs, 2);
  assert.equal(timers.pending().length, 1);

  stop();
  assert.equal(timers.pending().length, 0);
  assert.equal(visibility.listenerCount(), 0);
});

test("#2785: pollWhileVisible stops when task returns null or external AbortSignal fires", async (t) => {
  const timers = installControlledTimers(t);
  const visibility = installVisibilityDocument(t, false);

  let count = 0;
  pollWhileVisible(() => {
    count += 1;
    return count >= 2 ? null : 250;
  }, 250);

  await Promise.resolve();
  assert.equal(count, 1);
  timers.fireAll();
  await Promise.resolve();
  assert.equal(count, 2);
  assert.equal(timers.pending().length, 0);
  assert.equal(visibility.listenerCount(), 0);

  const external = new AbortController();
  let abortedRuns = 0;
  pollWhileVisible(
    () => {
      abortedRuns += 1;
    },
    250,
    { signal: external.signal, immediate: false }
  );
  assert.equal(abortedRuns, 0);
  assert.equal(timers.pending().length, 1);
  external.abort();
  assert.equal(timers.pending().length, 0);
  assert.equal(visibility.listenerCount(), 0);
});

test("#2785: tickWhileVisible pauses interval while hidden and ticks immediately on visibility return", (t) => {
  const timers = installControlledTimers(t);
  const visibility = installVisibilityDocument(t, true);

  let ticks = 0;
  const stop = tickWhileVisible(() => {
    ticks += 1;
  }, 1_000);
  t.after(() => stop());

  // Started hidden -> no interval scheduled.
  assert.equal(ticks, 0);
  assert.equal(timers.pending().length, 0);

  // Becoming visible ticks once immediately and starts the interval.
  visibility.setHidden(false);
  assert.equal(ticks, 1);
  assert.equal(timers.pending().length, 1);

  // Firing the interval while visible ticks again and stays scheduled.
  timers.fireNext();
  assert.equal(ticks, 2);
  assert.equal(timers.pending().length, 1);

  // Hiding stops the interval.
  visibility.setHidden(true);
  assert.equal(timers.pending().length, 0);

  stop();
  assert.equal(visibility.listenerCount(), 0);
});

test("#3017: paused polling keeps focus and visibility refresh, then resumes timed work", async (t) => {
  const timers = installControlledTimers(t);
  const visibility = installVisibilityDocument(t);
  const globals = globalThis as Record<string, unknown>;
  const previousWindow = globals.window;
  const events = new EventTarget();
  globals.window = events;
  t.after(() => {
    if (previousWindow === undefined) delete globals.window;
    else globals.window = previousWindow;
  });
  let busy = false;
  let runs = 0;
  const stop = pollWhileVisible(
    () => {
      runs += 1;
      return busy ? undefined : "pause";
    },
    5000,
    { refreshOnFocus: () => true }
  );
  t.after(stop);
  await Promise.resolve();
  assert.equal(runs, 1);
  assert.equal(timers.pending().length, 0);
  assert.equal(visibility.listenerCount(), 1);
  visibility.setHidden(true);
  visibility.setHidden(false);
  await Promise.resolve();
  assert.equal(runs, 2);
  assert.equal(timers.pending().length, 0);
  busy = true;
  events.dispatchEvent(new Event("focus"));
  await Promise.resolve();
  assert.equal(runs, 3);
  assert.equal(timers.pending().length, 1);
  busy = false;
  timers.fireNext();
  await Promise.resolve();
  assert.equal(runs, 4);
  assert.equal(timers.pending().length, 0);
  stop();
  events.dispatchEvent(new Event("focus"));
  assert.equal(runs, 4);
  assert.equal(visibility.listenerCount(), 0);
});
