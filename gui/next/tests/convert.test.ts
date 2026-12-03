import assert from "node:assert/strict";
import test from "node:test";
import { conversionChoices, convertRequest, outputParent, runFolder } from "../src/guided/convert.ts";

test("guided Convert switches from CRAM to BAM without passing CRAM-only settings", () => {
  const input = "/samples/fixture.cram";
  assert.ok(conversionChoices(input).some((item) => item.op === "bam/to-bam"));
  assert.equal(convertRequest({ input, op: "bam/to-cram" }), undefined);
  assert.deepEqual(convertRequest({ input, op: "bam/to-bam", version: "3.1" }), { input, network: "off" });
});

test("guided Convert sends a fraction for read subsets and refuses invalid or nonlocal inputs", () => {
  const input = "/samples/fixture.bam";
  const op = "extract/bam-subset";
  for (const percent of [0, 100, NaN, undefined]) {
    assert.equal(convertRequest({ input, op, percent }), undefined);
  }
  assert.equal(convertRequest({ input: "//files/fixture.bam", op, percent: 5 }), undefined);
  assert.equal(convertRequest({ input: `${input} `, op, percent: 5 }), undefined);
  assert.equal(convertRequest({ input, op, percent: 5, threads: 2.5 }), undefined);
  assert.deepEqual(convertRequest({ input, op, percent: 12.5 }), { input, fraction: 0.125, network: "off" });
});

test("guided Convert puts each run in a new child folder without nesting WGSEv6", () => {
  assert.equal(runFolder(outputParent("/WGSEv6/fixture.cram"), "one"), "/WGSEv6/convert-one");
  assert.equal(runFolder(outputParent("C:\\fixture.bam"), "two"), "C:\\WGSEv6\\convert-two");
  assert.equal(runFolder("D:\\", "three"), "D:\\convert-three");
});
