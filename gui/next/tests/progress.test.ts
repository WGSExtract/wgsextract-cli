import assert from "node:assert/strict";
import test from "node:test";
import { decodeEvent, readProgress as readJobProgress } from "../src/jobs/api.ts";
import { transferRate } from "../src/jobs/format.ts";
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
        bytes_per_second: 42_300_000,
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
      bytes_per_second: 42_300_000,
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
        bytes_per_second: 0,
        eta_s: -5,
        working_copy: { bytes: -1, idle_hours: 1 },
      })
    ),
    { stage: "sort" }
  );
});

test("job api readProgress and decodeEvent validate bytes_per_second", () => {
  for (const invalid of [0, -1, -42.5, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, "42", null]) {
    assert.equal(readJobProgress({ stage: "download", bytes_per_second: invalid })?.bytes_per_second, undefined);
  }
  assert.equal(readJobProgress({ stage: "download", bytes_per_second: 42_300_000 })?.bytes_per_second, 42_300_000);

  const validFrame = decodeEvent(
    'event: progress\nid: 7\ndata: {"stage":"download","bytes_done":512,"bytes_per_second":42300000}'
  );
  assert.deepEqual(validFrame, {
    type: "progress",
    progress: { stage: "download", bytes_done: 512, bytes_per_second: 42_300_000, seq: 7 },
  });

  const zeroFrame = decodeEvent(
    'event: progress\nid: 8\ndata: {"stage":"download","bytes_done":512,"bytes_per_second":0}'
  );
  assert.deepEqual(zeroFrame, {
    type: "progress",
    progress: { stage: "download", bytes_done: 512, seq: 8 },
  });
});

test("transferRate formats download speed across units", () => {
  assert.equal(transferRate(500), "500 bytes/s");
  assert.equal(transferRate(1_500), "1.5 kB/s");
  assert.equal(transferRate(42_300_000), "42.3 MB/s");
  assert.equal(transferRate(1_250_000_000), "1.3 GB/s");
});
