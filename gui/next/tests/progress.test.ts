import assert from "node:assert/strict";
import test from "node:test";
import { readProgress } from "../src/library.ts";

test("queued, unknown or invalid progress never renders as a measured zero", () => {
  for (const fraction of [null, "0.5", -0.5, 1.5]) {
    assert.equal(readProgress(JSON.stringify({ fraction })).fraction, undefined);
  }
  assert.equal(readProgress('{"fraction": 0}').fraction, 0);
});

test("readProgress preserves full progress metadata and drops invalid fields", () => {
  assert.deepEqual(
    readProgress(
      JSON.stringify({
        stage: "sort",
        step: "Sort reads",
        step_status: "running",
        message: "Sorting coordinates",
        fraction: 0.9,
        fraction_scope: "step",
        bytes_done: 1024,
        bytes_total: 2048,
        eta_s: 45,
        working_copy: { bytes: 4096, idle_hours: 1.5 },
      })
    ),
    {
      stage: "sort",
      step: "Sort reads",
      step_status: "running",
      message: "Sorting coordinates",
      fraction: 0.9,
      fraction_scope: "step",
      bytes_done: 1024,
      bytes_total: 2048,
      eta_s: 45,
      working_copy: { bytes: 4096, idle_hours: 1.5 },
    }
  );
  assert.deepEqual(
    readProgress(
      JSON.stringify({
        stage: "sort",
        step_status: "bogus",
        fraction_scope: "chunk",
        eta_s: -5,
        working_copy: { bytes: -1, idle_hours: 1 },
      })
    ),
    { stage: "sort" }
  );
});
