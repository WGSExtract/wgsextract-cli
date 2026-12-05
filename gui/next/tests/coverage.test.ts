import assert from "node:assert/strict";
import test from "node:test";
import { coverageState, formatDepth, measuredChromosomes } from "../src/coverage/model.ts";

test("coverage distinguishes unknown, zero and a small non-zero depth", () => {
  assert.equal(formatDepth(undefined), undefined);
  assert.equal(formatDepth(0), "0×");
  assert.equal(formatDepth(0.09), "<0.1×");
  assert.equal(formatDepth(0.004, true), "≈ <0.1×");
  assert.equal(coverageState(undefined), "Not measured");
  assert.equal(coverageState(0), "Measured");
  assert.equal(coverageState(0, true), "Sampled");
});

test("breadth alone never fills a chromosome depth bar; a measured zero still counts", () => {
  const rows = [
    { name: "chr1", breadth_pct: 0 },
    { name: "chr2", depth: 0 },
    { name: "chrX", depth: 15 },
  ];
  assert.deepEqual(measuredChromosomes(rows), rows.slice(1));
});
