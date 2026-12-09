import assert from "node:assert/strict";
import test from "node:test";
import { availableBytes, estimatedBytes, estimatedTime, estimateParts } from "../src/guided/estimate-format.ts";
import { bytes, duration, estimateSummary, positiveBytes } from "../src/tools/estimates.ts";
import type { Estimate } from "../src/tools/api.ts";

const emptyEstimate: Estimate = {
  ready: true,
  diagnostics: [],
  steps: [],
  output_bytes: null,
  temp_bytes: null,
  memory_bytes: null,
  download_bytes: null,
  wall_time_class: null,
  disk: [],
  uncertainty: [],
};

test("#2285: unknown, null, and zero guided estimates produce no summary parts", () => {
  assert.deepEqual(estimateParts(undefined), []);
  assert.deepEqual(estimateParts(emptyEstimate), []);
  assert.deepEqual(
    estimateParts({
      ...emptyEstimate,
      output_bytes: 0,
      temp_bytes: 0,
      memory_bytes: 0,
      download_bytes: 0,
      disk: [{ paths: ["/data"], estimated_bytes: 0, available_bytes: null, components: {} }],
    }),
    []
  );
  assert.equal(estimatedBytes(0), undefined);
  assert.equal(estimatedBytes(null), undefined);
  assert.equal(estimatedBytes(undefined), undefined);
  assert.equal(estimatedBytes(Number.NaN), undefined);
  assert.equal(estimatedTime(null), undefined);
  assert.equal(estimatedTime(undefined), undefined);
  assert.equal(availableBytes(null), undefined);
  assert.equal(availableBytes(0), "0 bytes");
});

test("#2285: guided estimateParts includes only known non-zero values without placeholders", () => {
  const parts = estimateParts({
    ...emptyEstimate,
    output_bytes: 18_500_000,
    temp_bytes: 0,
    wall_time_class: "under_hour",
    disk: [
      { paths: ["/data"], estimated_bytes: 18_500_000, available_bytes: 50_000_000_000, components: {} },
      { paths: ["/tmp"], estimated_bytes: 0, available_bytes: 12_000_000_000, components: {} },
      { paths: ["/out"], estimated_bytes: 4_000_000, available_bytes: null, components: {} },
    ],
  });
  assert.deepEqual(
    parts.map(({ key, label, value }) => ({ key, label, value })),
    [
      { key: "output", label: "Output:", value: "18.5 MB" },
      { key: "time", label: "Time:", value: "Under an hour" },
      { key: "disk-0", label: undefined, value: "Disk 50 GB available · 18.5 MB needed" },
      { key: "disk-1", label: undefined, value: "Disk 12 GB available" },
      { key: "disk-2", label: undefined, value: "Disk 4 MB needed" },
    ]
  );
});

test("#2285: tool estimate helpers omit zero and unknown values", () => {
  assert.equal(estimateSummary(emptyEstimate), "");
  assert.equal(
    estimateSummary({ ...emptyEstimate, output_bytes: 0, memory_bytes: 0, temp_bytes: 0, wall_time_class: null }),
    ""
  );
  assert.equal(duration(emptyEstimate), undefined);
  assert.equal(positiveBytes(0), undefined);
  assert.equal(positiveBytes(null), undefined);
  assert.equal(bytes(null), undefined);
  assert.equal(bytes(0), "0 B");
  assert.equal(
    estimateSummary({ ...emptyEstimate, wall_time_class: "under_hour", memory_bytes: 1024 ** 2, output_bytes: 0 }),
    "Under an hour · 1 MiB peak RAM"
  );
});
