import assert from "node:assert/strict";
import test from "node:test";
import { exploreSchedules } from "./support/schedule.mjs";

const {
  acquireJobResultLease,
  waitForJobResultReaders,
  withJobServerRestart,
  withJobSubmission,
} = await import("../dist/web/src/server/job-admission-gate.js");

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

test("#2254: every ordering of a library comparison, a result read and an allowed-folder restart stops only an idle server", async (t) => {
  // Waits outlast the exploration, so every schedule ends with the restart applied.
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const schedules = await exploreSchedules(({ hold }) => {
    const server = fakeServer();
    let current = { url: "http://127.0.0.1:41001/v1", token: "generation-1" };
    const stopped = new Set();
    const comparing = new Set();
    const violations = [];
    return {
      operations: {
        // The desktop bridge holds the gate for the whole /v1/library/suggest exchange.
        comparison: () => withJobSubmission(server, async () => {
          const address = current;
          comparing.add(address);
          await hold("comparison:worker");
          if (stopped.has(address)) violations.push("comparison answered by a stopped server");
          comparing.delete(address);
        }, { waitMs: 60_000 }),
        // runJob, referenceJob and checkNextTools take a reader lease when the CLI accepts their job.
        reader: async () => {
          const { address, release } = await withJobSubmission(server, async () => {
            const address = current;
            return { address, release: acquireJobResultLease(server, address) };
          }, { waitMs: 60_000 });
          try {
            await hold("reader:final-getJob");
            if (stopped.has(address)) violations.push("final result read from a stopped server");
          } finally {
            release();
          }
        },
        // The allowed-roots apply: idle check, wait for result readers, then stop and replace.
        restart: () => withJobServerRestart(server, async () => {
          const active = current;
          await hold("restart:idle-check");
          if (!await waitForJobResultReaders(server, active, 60_000)) return "deferred";
          if (comparing.has(active)) violations.push("server stopped mid-comparison");
          stopped.add(active);
          current = { url: "http://127.0.0.1:41002/v1", token: "generation-2" };
          return "applied";
        }),
      },
      check(outcomes) {
        assert.deepEqual(violations, []);
        assert.deepEqual(Object.values(outcomes).map(({ status }) => status), ["fulfilled", "fulfilled", "fulfilled"]);
        assert.equal(outcomes.restart.value, "applied");
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2254: result reader leases are counted per address, release once, and a stuck reader defers the restart", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const server = fakeServer();
  const first = { url: "http://127.0.0.1:41001/v1", token: "tok-1" };
  const second = { url: "http://127.0.0.1:41002/v1", token: "tok-2" };

  const idle = (address) => waitForJobResultReaders(server, address, 0);
  assert.equal(await idle(first), true);

  const releaseFirstA = acquireJobResultLease(server, first);
  const releaseFirstB = acquireJobResultLease(server, first);
  const releaseSecond = acquireJobResultLease(server, second);
  let drained;
  const waiting = waitForJobResultReaders(server, first, 500).then((result) => { drained = result; });

  // A repeated release counts once, so one reader on this address still holds the wait.
  releaseFirstA();
  releaseFirstA();
  await new Promise(setImmediate);
  assert.equal(drained, undefined);
  assert.equal(await idle(first), false);

  // The last reader on this address ends the wait, whatever other addresses still hold.
  releaseFirstB();
  await waiting;
  assert.equal(drained, true);
  assert.equal(await idle(first), true);
  assert.equal(await idle(second), false);

  // A reader that outlasts the wait reports false instead of hanging, so the restart is deferred.
  const stuck = waitForJobResultReaders(server, second, 40);
  t.mock.timers.tick(40);
  assert.equal(await stuck, false);
  releaseSecond();
  assert.equal(await idle(second), true);
});
