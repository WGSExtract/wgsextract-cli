import assert from "node:assert/strict";
import test from "node:test";
import type { Job, JobsApi } from "../src/jobs/api.ts";
import { waitForDownload } from "../src/tools/public-data.ts";
import { waitForRepairJob } from "../src/tools/inline-repair.ts";
import { installControlledTimers } from "./schedule.ts";

for (const name of ["waitForDownload", "waitForRepairJob"] as const) {
  test(`#2785: ${name} pauses hidden status reads, resumes and completes`, async (t) => {
    const original = Object.getOwnPropertyDescriptor(globalThis, "document");
    const events = new EventTarget();
    let hidden = true;
    Object.defineProperty(globalThis, "document", {
      configurable: true,
      value: {
        get hidden() {
          return hidden;
        },
        addEventListener: events.addEventListener.bind(events),
        removeEventListener: events.removeEventListener.bind(events),
      },
    });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, "document", original);
      else Reflect.deleteProperty(globalThis, "document");
    });
    const timers = installControlledTimers(t);
    let reads = 0;
    const api = {
      get: (id: string) => {
        reads += 1;
        return Promise.resolve({ id, status: reads < 2 ? "running" : "succeeded" } as Job);
      },
    } as unknown as JobsApi;
    const controller = new AbortController();
    t.after(() => controller.abort());
    const terminals: string[] = [];
    const result =
      name === "waitForDownload"
        ? waitForDownload(api, "status-job", controller.signal)
        : waitForRepairJob("status-job", controller.signal, api, 600, {
            onTerminal: (job) => terminals.push(job.status),
          });
    void result.catch(() => undefined);
    assert.equal(reads, 0);
    const change = (value: boolean) => {
      hidden = value;
      events.dispatchEvent(new Event("visibilitychange"));
    };
    change(false);
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
    assert.equal(reads, 1);
    change(true);
    timers.fireAll();
    assert.equal(reads, 1);
    change(false);
    assert.equal(await result, "succeeded");
    assert.equal(reads, 2);
    assert.deepEqual(terminals, name === "waitForRepairJob" ? ["succeeded"] : []);
    change(true);
    change(false);
    assert.equal(reads, 2);
    assert.equal(timers.pending().length, 0);
    change(true);
    const cancelled = new AbortController();
    const waiting =
      name === "waitForDownload"
        ? waitForDownload(api, "cancelled-job", cancelled.signal)
        : waitForRepairJob("cancelled-job", cancelled.signal, api);
    cancelled.abort();
    await assert.rejects(waiting, { name: "AbortError" });
    assert.equal(reads, 2);
    assert.equal(timers.pending().length, 0);
  });
}

test("#2785: waitForRepairJob retains visible focus recovery after a transient failure", async (t) => {
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const events = new EventTarget();
  const focus = new EventTarget();
  let hidden = false;
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      get hidden() {
        return hidden;
      },
      addEventListener: events.addEventListener.bind(events),
      removeEventListener: events.removeEventListener.bind(events),
    },
  });
  Object.defineProperty(globalThis, "window", { configurable: true, value: focus });
  t.after(() => {
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else Reflect.deleteProperty(globalThis, "window");
  });
  const timers = installControlledTimers(t);
  let reads = 0;
  const notifications: string[] = [];
  const api = {
    get: (id: string) => {
      reads += 1;
      return reads === 1
        ? Promise.reject(new Error("Temporary failure"))
        : Promise.resolve({ id, status: "succeeded" } as Job);
    },
  } as unknown as JobsApi;
  const controller = new AbortController();
  t.after(() => controller.abort());
  const result = waitForRepairJob("recovering-job", controller.signal, api, 600, {
    onTransientError: () => notifications.push("transient"),
    onRecovered: () => notifications.push("recovered"),
    onTerminal: () => notifications.push("terminal"),
  });
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
  assert.deepEqual(notifications, ["transient"]);
  assert.equal(timers.pending()[0]?.delayMs, 2_000);
  hidden = true;
  events.dispatchEvent(new Event("visibilitychange"));
  focus.dispatchEvent(new Event("focus"));
  assert.equal(reads, 1);
  // Focus recovery must still work before the retry timer, but only when visible.
  hidden = false;
  focus.dispatchEvent(new Event("focus"));
  assert.equal(await result, "succeeded");
  assert.deepEqual(notifications, ["transient", "recovered", "terminal"]);
  assert.equal(reads, 2);
  assert.equal(timers.pending().length, 0);
});
