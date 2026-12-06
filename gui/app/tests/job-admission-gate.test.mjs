import assert from "node:assert/strict";
import test from "node:test";

const { withJobServerRestart, withJobSubmission } = await import("../dist/web/src/server/job-admission-gate.js");

function fakeServer() {
  return {
    address: async () => undefined,
    activeAddress: () => undefined,
    stop: async () => undefined,
  };
}

test("#2197: submission waiting on a restart does not overlap a second consecutive restart", async () => {
  const server = fakeServer();
  const events = [];
  const holdFirst = Promise.withResolvers();
  const firstEntered = Promise.withResolvers();
  const holdSecond = Promise.withResolvers();
  const secondEntered = Promise.withResolvers();
  let restart2Running = false;
  let overlapped = false;
  let restart2;

  const restart1 = withJobServerRestart(server, async () => {
    events.push("restart1:start");
    firstEntered.resolve();
    await holdFirst.promise;
    // Queue restart #2 ahead of the submission's wake microtask so restart #2 takes
    // the gate right after restart #1 releases and before the submission resumes.
    queueMicrotask(() => {
      restart2 = withJobServerRestart(server, async () => {
        restart2Running = true;
        events.push("restart2:start");
        secondEntered.resolve();
        await holdSecond.promise;
        restart2Running = false;
        events.push("restart2:end");
      });
    });
    events.push("restart1:end");
  });

  await firstEntered.promise;

  const submission = withJobSubmission(server, async () => {
    if (restart2Running) overlapped = true;
    events.push("submission");
    return "submitted";
  }, { waitMs: 2_000 });

  holdFirst.resolve();
  await restart1;
  await secondEntered.promise;

  // Give the microtask queue and timers a turn to verify the submission stays blocked during restart #2.
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.equal(overlapped, false, "submission must not enter while restart #2 holds the gate");
  assert.deepEqual(events, ["restart1:start", "restart1:end", "restart2:start"]);

  holdSecond.resolve();
  await restart2;
  assert.equal(await submission, "submitted");
  assert.equal(overlapped, false);
  assert.deepEqual(events, ["restart1:start", "restart1:end", "restart2:start", "restart2:end", "submission"]);
});

test("#2197: submission and restart chained on restart1.then never overlap", async () => {
  const server = fakeServer();
  const holdFirst = Promise.withResolvers();
  const firstEntered = Promise.withResolvers();
  const holdSecond = Promise.withResolvers();
  const holdSubmission = Promise.withResolvers();
  let activeRestarts = 0;
  let activeSubmissions = 0;
  let overlapped = false;

  const restart1 = withJobServerRestart(server, async () => {
    activeRestarts += 1;
    firstEntered.resolve();
    await holdFirst.promise;
    activeRestarts -= 1;
  });

  await firstEntered.promise;

  const submission = withJobSubmission(server, async () => {
    activeSubmissions += 1;
    if (activeRestarts > 0) overlapped = true;
    await holdSubmission.promise;
    activeSubmissions -= 1;
    return "ok";
  }, { waitMs: 2_000 });

  const restart2 = restart1.then(() => withJobServerRestart(server, async () => {
    activeRestarts += 1;
    if (activeSubmissions > 0) overlapped = true;
    await holdSecond.promise;
    activeRestarts -= 1;
  }));

  holdFirst.resolve();
  await new Promise((resolve) => setTimeout(resolve, 25));
  assert.equal(overlapped, false, "chained restart #2 and woken submission must stay mutually exclusive");

  holdSubmission.resolve();
  holdSecond.resolve();
  assert.equal(await submission, "ok");
  await restart2;
  assert.equal(overlapped, false);
});

test("#2197: consecutive restarts preserve the submission's original wait deadline", async () => {
  const server = fakeServer();
  const holdFirst = Promise.withResolvers();
  const firstEntered = Promise.withResolvers();
  const holdSecond = Promise.withResolvers();
  const secondEntered = Promise.withResolvers();
  let restart2;

  const restart1 = withJobServerRestart(server, async () => {
    firstEntered.resolve();
    await holdFirst.promise;
    queueMicrotask(() => {
      restart2 = withJobServerRestart(server, async () => {
        secondEntered.resolve();
        await holdSecond.promise;
      });
    });
  });

  await firstEntered.promise;
  const startedAt = Date.now();
  const submission = withJobSubmission(server, async () => "never", { waitMs: 90 });

  // Hold restart #1 for 55 ms, then immediately hand off to restart #2.
  // The original 90 ms deadline must expire ~35 ms into restart #2 rather than resetting to 90 ms.
  await new Promise((resolve) => setTimeout(resolve, 55));
  holdFirst.resolve();
  await restart1;
  await secondEntered.promise;

  await assert.rejects(
    submission,
    (error) => error.status === 503 && error.code === "job_server_restarting",
  );
  const elapsed = Date.now() - startedAt;
  assert.ok(elapsed < 160, `expected original 90 ms deadline rather than reset timeout (elapsed ${elapsed} ms)`);

  holdSecond.resolve();
  await restart2;
});
