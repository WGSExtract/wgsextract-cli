import assert from "node:assert/strict";
import test from "node:test";
import { analyses, analysisItem, analysisPeople, analysisTotals, currentResult } from "../src/batch/analyses.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import type { Estimate } from "../src/tools/api.ts";

const file = (name: string, extra: Partial<GenomeFile> = {}): GenomeFile => ({
  id: name, name, location: `/fixture/${name}`, tag: name.split(".").at(-1)?.toUpperCase() ?? "",
  status: "ready", size_gb: 1, ...extra,
});
const person = (name: string, ...files: GenomeFile[]): Person => ({ id: name, name, files });
function analysis(op: string) {
  const found = analyses.find((recipe) => recipe.op === op);
  assert.ok(found);
  return found;
}

test("#1993: Y batches refuse female Library evidence and show the unknown-sex warning", () => {
  const people = [
    person("Known female", file("best.bam", { readiness: { index: "present" } }), file("other.vcf", { sex: "Female" })),
    person("Known male", file("male.bam", { sex: "Male", readiness: { index: "present" } })),
    person("Unknown", file("unknown.cram", { readiness: { index: "present" } })),
  ];
  const rows = new Map(analysisPeople(analysis("lineage/y-haplogroup"), people).map((row) => [row.person.name, row]));
  assert.equal(rows.get("Known female")?.source, undefined);
  assert.match(rows.get("Known female")?.reason ?? "", /female/);
  assert.ok(rows.get("Known male")?.source);
  assert.equal(rows.get("Known male")?.warning, undefined);
  assert.ok(rows.get("Unknown")?.source);
  assert.match(rows.get("Unknown")?.warning ?? "", /unknown/);
});

test("#1993: batch recipes prefer usable higher-information files and explain a missing index", () => {
  const reads = file("reads.bam", { readiness: { index: "missing" } });
  const kit = file("raw.txt", { tag: "RAW" });
  const [unindexed] = analysisPeople(analysis("info/coverage-sample"), [person("Fixture", reads, kit)]);
  assert.equal(unindexed.source, undefined);
  assert.match(unindexed.reason, /index/);
  const local = file("reads.cram", { readiness: { index: "present" } });
  const [ready] = analysisPeople(analysis("qc/ancestry"), [person("Fixture", reads, kit, local)]);
  assert.equal(ready.source?.file.id, local.id);
  const [kitOnly] = analysisPeople(analysis("qc/ancestry"), [person("Fixture", reads, kit)]);
  assert.equal(kitOnly.source?.file.id, kit.id);
});

test("#1993: a result is skipped only with a current receipt for the same source and recipe", () => {
  const recipe = analysis("qc/ancestry");
  const [row] = analysisPeople(recipe, [person("Fixture", file("reads.bam"))]);
  const item = analysisItem(recipe, row);
  assert.ok(item);
  const schema = { properties: { bootstrap: { type: "integer", default: 100 } } };
  const params = { input: "/fixture/reads.bam", bootstrap: 100, network: "off" };
  const receipt = { op: recipe.op, params, current: true };
  assert.ok(currentResult(item, receipt, schema));
  assert.equal(currentResult(item, { ...receipt, current: false }, schema), false);
  assert.equal(currentResult(item, { ...receipt, params: { ...params, bootstrap: 0 } }, schema), false);
  assert.equal(currentResult(item, { ...receipt, params: { ...params, input: "/fixture/other.bam" } }, schema), false);
});

test("#1993: aggregate estimates sum known bounds and keep unknowns separate", () => {
  const known: Estimate = {
    ready: true, diagnostics: [], steps: [], uncertainty: [], output_bytes: 10, temp_bytes: 0,
    memory_bytes: null, download_bytes: null, wall_time_class: "under_hour",
  };
  const totals = analysisTotals([known, { ...known, output_bytes: 20, temp_bytes: null, wall_time_class: "one_to_four_hours" }, undefined]);
  assert.deepEqual(totals.output, { known: 30, count: 2, unknown: 1 });
  assert.deepEqual(totals.temp, { known: 0, count: 1, unknown: 2 });
  assert.deepEqual(totals.time, { lower: 1, upper: 5, count: 2, unknown: 1 });
});
