import assert from "node:assert/strict";
import test from "node:test";
import { exploreSchedules } from "./support/schedule.mjs";

test("#2294: exploreSchedules fails a schedule when an operation rejects and no check is supplied", async () => {
  await assert.rejects(
    () => exploreSchedules(({ hold }) => ({
      operations: {
        first: async () => {
          await hold("first:mid");
          assert.fail("race invariant failed");
        },
        second: async () => "ok",
      },
    })),
    (error) => {
      assert.match(error.message, /^Schedule \[[^\]]*first:start[^\]]*first:mid[^\]]*\] failed: first rejected: race invariant failed$/);
      assert.ok(error.cause instanceof assert.AssertionError);
      return true;
    },
  );
});

test("#2294: exploreSchedules allows expected operation rejections when a check inspects outcomes", async () => {
  const schedules = await exploreSchedules(() => ({
    operations: {
      failing: async () => {
        throw new Error("expected rejection");
      },
      succeeding: async () => "ok",
    },
    check(outcomes) {
      assert.equal(outcomes.failing.status, "rejected");
      assert.match(outcomes.failing.reason.message, /expected rejection/);
      assert.equal(outcomes.succeeding.status, "fulfilled");
      assert.equal(outcomes.succeeding.value, "ok");
    },
  }));
  assert.equal(schedules, 2);
});
