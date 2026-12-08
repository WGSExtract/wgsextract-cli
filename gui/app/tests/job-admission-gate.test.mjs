import assert from "node:assert/strict";
import test from "node:test";
import { exploreSchedules } from "./support/schedule.mjs";

const { withJobServerRestart, withJobSubmission } = await import("../dist/web/src/server/job-admission-gate.js");

function fakeServer() {
  return {
    address: async () => undefined,
    activeAddress: () => undefined,
    stop: async () => undefined,
  };
}

test("#2197: every ordering of chained restarts, a late restart and a submission keeps job admission exclusive", async () => {
  const schedules = await exploreSchedules(({ hold }) => {
    const server = fakeServer();
    const inside = new Set();
    const overlaps = [];
    const exclusive = (name) => async () => {
      for (const other of inside) {
        if (name.startsWith("restart") || other.startsWith("restart")) overlaps.push(`${name} entered during ${other}`);
      }
      inside.add(name);
      await hold(`${name}:inside`);
      inside.delete(name);
      return name;
    };
    return {
      operations: {
        // A second Apply chained on the first resumes in the same microtask turn as the woken submission.
        restarts: () => withJobServerRestart(server, exclusive("restart1"))
          .then(() => withJobServerRestart(server, exclusive("restart2"))),
        lateRestart: () => withJobServerRestart(server, exclusive("restart3")),
        submit: () => withJobSubmission(server, exclusive("submit"), { waitMs: 60_000 }),
      },
      check(outcomes) {
        assert.deepEqual(overlaps, []);
        assert.deepEqual(Object.values(outcomes).map(({ status }) => status), ["fulfilled", "fulfilled", "fulfilled"]);
      },
    };
  }, { sameTick: true });
  assert.ok(schedules > 1);
});

test("#2197: a submission woken between consecutive restarts keeps its original deadline and then gets a 503", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const server = fakeServer();
  const releaseFirst = Promise.withResolvers();
  const releaseSecond = Promise.withResolvers();
  let secondEntered = false;
  const startSecond = () => withJobServerRestart(server, async () => {
    secondEntered = true;
    await releaseSecond.promise;
  });
  let second;
  const first = withJobServerRestart(server, async () => {
    await releaseFirst.promise;
    // Two hops: the first restart's release wakes the submission, then the second restart takes the
    // gate before the submission's continuation rechecks it.
    queueMicrotask(() => queueMicrotask(() => { second = startSecond(); }));
  });
  const submission = withJobSubmission(server, async () => "admitted", { waitMs: 90 });
  let settled = false;
  submission.then(() => { settled = true; }, () => { settled = true; });

  t.mock.timers.tick(55);
  releaseFirst.resolve();
  await first;
  await new Promise(setImmediate);
  assert.equal(secondEntered, true);
  t.mock.timers.tick(34);
  await new Promise(setImmediate);
  assert.equal(settled, false);
  t.mock.timers.tick(1);
  await new Promise(setImmediate);
  assert.equal(settled, true, "the submission must give up at its original deadline");
  await assert.rejects(
    submission,
    (error) => error.status === 503 && error.code === "job_server_restarting" && /Applying folder permissions/.test(error.message),
  );
  releaseSecond.resolve();
  await second;
});
