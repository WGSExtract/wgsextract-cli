import assert from "node:assert/strict";
import test from "node:test";
import { ancestryRows, ancestrySource, reportedPopulations, reportedYMarkerCount, runFolder, supportsLineage } from "../src/guided/ancestry.ts";

test("registered RAW kits are selectable without offering haplogroups", () => {
  const kit = "/data/DNA-test.RAW.gz";
  assert.equal(ancestrySource(kit), "kit");
  assert.equal(supportsLineage(kit, "y"), false);
  assert.equal(supportsLineage(kit, "mt"), false);
});

test("ancestry shows only proportions reported for the selected level, without invented intervals", () => {
  const metrics = {
    ancestry_k7_west: 0.6, ancestry_k7_west_lower: 0.4, ancestry_k7_west_upper: 0.7,
    ancestry_k7_east: 0.4, ancestry_k7_east_lower: 0.3,
    ancestry_k7_invalid: 1.1, ancestry_k12_west: 0.5,
  };
  assert.deepEqual(ancestryRows(metrics, 7), [
    { label: "west", share: 0.6, interval: [0.4, 0.7] },
    { label: "east", share: 0.4, interval: [] },
  ]);
  assert.deepEqual(ancestryRows(metrics, 12), [{ label: "west", share: 0.5, interval: [] }]);
});

test("guided results use distinct output directories even beside the same source", () => {
  assert.equal(runFolder("/data/WGSEv6/reads.bam", "first"), "/data/WGSEv6/ancestry-first");
  assert.equal(runFolder("/data/WGSEv6/reads.bam", "second"), "/data/WGSEv6/ancestry-second");
  assert.equal(runFolder("C:\\genomes\\reads.bam", "first"),
    "C:\\genomes\\WGSEv6\\ancestry-first");
});

test("#1992: lineage only shows a valid marker count recorded for the displayed prediction", () => {
  const details = { predictions: [{ Hg: "J1", Valid_markers: "30" }, { Hg: "H1", Valid_markers: "not reported" }] };
  assert.equal(reportedYMarkerCount(details, "J1"), 30);
  assert.equal(reportedYMarkerCount(details, "H1"), undefined);
  assert.equal(reportedYMarkerCount(details, "J2"), undefined);
});

test("#1992: component populations come only from the saved reference panel at the displayed resolution", () => {
  const details = { reference_populations: { ancestry_k7_west_asia: ["A", "B"], ancestry_k12_west_asia: ["C"] } };
  assert.deepEqual(reportedPopulations(details, 7, "west asia"), ["A", "B"]);
  assert.deepEqual(reportedPopulations(details, 12, "west asia"), ["C"]);
  assert.deepEqual(reportedPopulations(details, 7, "europe"), []);
});
