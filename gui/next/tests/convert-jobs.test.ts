import assert from "node:assert/strict";
import test from "node:test";
import { watchConversion } from "../src/guided/convert-jobs.ts";
import { installControlledTimers, installDesktopGlobals } from "./schedule.ts";

test("#2785: watchConversion pauses hidden polls and refreshes on visibility return", async (t) => {
  let reads = 0;
  installDesktopGlobals(t, () => () => {
    reads += 1;
    return Promise.resolve(Response.json({ id: "conversion", status: reads < 3 ? "running" : "succeeded" }));
  });
  const timers = installControlledTimers(t);
  const events = new EventTarget();
  let hidden = true;
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      get hidden() {
        return hidden;
      },
      querySelector: () => null,
      addEventListener: events.addEventListener.bind(events),
      removeEventListener: events.removeEventListener.bind(events),
    },
  });
  const setHidden = (value: boolean) => {
    hidden = value;
    events.dispatchEvent(new Event("visibilitychange"));
  };
  const statuses: string[] = [];
  const stop = watchConversion(
    "conversion",
    (status) => statuses.push(status),
    () => assert.fail("unexpected failure")
  );
  t.after(stop);
  assert.equal(reads, 0);
  const settle = async () => {
    for (let i = 0; i < 30; i += 1) await Promise.resolve();
  };
  setHidden(false);
  await settle();
  assert.deepEqual(statuses, ["running"]);
  assert.ok(timers.pending().some(({ delayMs }) => delayMs === 2_000));
  setHidden(true);
  assert.ok(!timers.pending().some(({ delayMs }) => delayMs === 2_000));
  setHidden(false);
  await settle();
  assert.equal(reads, 2);
  timers.fireNext();
  await settle();
  assert.deepEqual(statuses, ["running", "running", "succeeded"]);
  setHidden(true);
  setHidden(false);
  assert.equal(reads, 3);
});
