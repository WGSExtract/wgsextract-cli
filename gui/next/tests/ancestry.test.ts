import assert from "node:assert/strict";
import test from "node:test";
import {
  ancestryRows,
  ancestrySource,
  reportedPopulations,
  reportedYMarkerCount,
  runFolder,
  supportsLineage,
} from "../src/guided/ancestry.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { historicYResultNotice, yResultForceNote } from "../src/sample-sex.ts";
import { preferredLineage, yMarkerEvidence } from "../src/y-result.ts";

test("#2102: archived lineage prefers an attributable result and distinguishes a forced run from a female source", () => {
  const person: Person = { id: "fixture", name: "Fixture", files: [] };
  const file: GenomeFile = {
    id: "reads",
    name: "reads.bam",
    tag: "BAM",
    size_gb: 1,
    status: "ready",
    y_sex_evidence: { value: "Female", method: "chrX/chrY depth", confidence: "medium", declared: false },
  };
  const job = { op: "lineage/y-haplogroup", result: { metrics: { haplogroup: "R1b-L21" } } };
  const questionable = { job, file };
  const forced = { job: { ...job, params: { force: true } }, file };
  assert.match(historicYResultNotice(job, person, file) ?? "", /Not meaningful/);
  assert.equal(preferredLineage([questionable], person, true), undefined);
  assert.equal(preferredLineage([questionable], person), questionable);
  assert.equal(preferredLineage([questionable, forced], person), forced);
  assert.equal(historicYResultNotice(forced.job, person, file), undefined);
  assert.equal(yResultForceNote(forced.job), "Run with Force (sex check overridden)");
});

test("registered RAW kits are selectable without offering haplogroups", () => {
  const kit = "/data/DNA-test.RAW.gz";
  assert.equal(ancestrySource(kit), "kit");
  assert.equal(supportsLineage(kit, "y"), false);
  assert.equal(supportsLineage(kit, "mt"), false);
});

test("ancestry shows only proportions reported for the selected level, without invented intervals", () => {
  const metrics = {
    ancestry_k7_west: 0.6,
    ancestry_k7_west_lower: 0.4,
    ancestry_k7_west_upper: 0.7,
    ancestry_k7_east: 0.4,
    ancestry_k7_east_lower: 0.3,
    ancestry_k7_invalid: 1.1,
    ancestry_k12_west: 0.5,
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
  assert.equal(runFolder("C:\\genomes\\reads.bam", "first"), "C:\\genomes\\WGSEv6\\ancestry-first");
});

test("#1992: lineage only shows a valid marker count recorded for the displayed prediction", () => {
  const details = {
    predictions: [
      { Hg: "J1", Valid_markers: "30" },
      { Hg: "H1", Valid_markers: "not reported" },
    ],
  };
  assert.equal(reportedYMarkerCount(details, "J1"), 30);
  assert.equal(reportedYMarkerCount(details, "H1"), undefined);
  assert.equal(reportedYMarkerCount(details, "J2"), undefined);
});

test("#2117: Y evidence distinguishes path from final branch and preserves a recorded zero", () => {
  const evidence = yMarkerEvidence({
    path_derived_markers: 530,
    path_ancestral_markers: 0,
    terminal_derived_markers: 2,
    terminal_ancestral_markers: 0,
  });
  assert.equal(
    evidence.summary,
    "Supported by 530 derived markers along the path (0 ancestral); 2 on the final branch."
  );
  assert.equal(evidence.terminalAncestral, "On the final branch: 0 ancestral.");
});

test("#2117: missing Y evidence never becomes a zero or a warning", () => {
  const older = yMarkerEvidence({ qc_score: 1 });
  assert.deepEqual(older, { summary: "", terminalAncestral: undefined, few: false, conflict: false });
  const partial = yMarkerEvidence({
    path_derived_markers: null,
    path_ancestral_markers: 5,
    terminal_derived_markers: 1,
  });
  assert.equal(partial.summary, "Along the path: 5 ancestral. 1 derived marker on the final branch.");
  assert.equal(partial.few || partial.conflict, false);
  assert.equal(yMarkerEvidence({ path_derived_markers: 1 }).summary, "Supported by 1 derived marker along the path.");
});

test("#2117: sparse support and conflicting markers are independent flags with strict cutoffs", () => {
  for (const [derived, ancestral, few, conflict] of [
    [0, 0, true, false],
    [18, 2, true, false],
    [19, 3, true, true],
    [20, 0, false, false],
    [30, 10, false, true],
  ] as const) {
    const result = yMarkerEvidence({ path_derived_markers: derived, path_ancestral_markers: ancestral, qc1_score: 1 });
    assert.deepEqual([result.few, result.conflict], [few, conflict], `${derived} derived, ${ancestral} ancestral`);
  }
});

test("#1992: component populations come only from the saved reference panel at the displayed resolution", () => {
  const details = { reference_populations: { ancestry_k7_west_asia: ["A", "B"], ancestry_k12_west_asia: ["C"] } };
  assert.deepEqual(reportedPopulations(details, 7, "west asia"), ["A", "B"]);
  assert.deepEqual(reportedPopulations(details, 12, "west asia"), ["C"]);
  assert.deepEqual(reportedPopulations(details, 7, "europe"), []);
});
