import assert from "node:assert/strict";
import test from "node:test";
import { withPausedPollClock } from "./poll-clock.mjs";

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
