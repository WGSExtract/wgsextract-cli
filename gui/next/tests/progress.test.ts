import assert from "node:assert/strict";
import test from "node:test";
import { readProgress } from "../src/library.ts";

test("queued, unknown or invalid progress never renders as a measured zero", () => {
  for (const fraction of [null, "0.5", -0.5, 1.5]) {
    assert.equal(readProgress(JSON.stringify({ fraction })).fraction, undefined);
  }
  assert.equal(readProgress('{"fraction": 0}').fraction, 0);
});
