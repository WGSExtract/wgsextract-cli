import assert from "node:assert/strict";
import test from "node:test";
import {
  analyses,
  analysisItem,
  analysisPeople,
  analysisTotals,
  currentAnalysisSource,
  currentResult,
  missingGenome,
} from "../src/batch/analyses.ts";
import { downloadDisclosure } from "../src/batch/consent.ts";
import { resultHeadline } from "../src/jobs/result-headline.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import type { Estimate } from "../src/tools/api.ts";

const file = (name: string, extra: Partial<GenomeFile> = {}): GenomeFile => ({
  id: name,
  name,
  location: `/fixture/${name}`,
  tag: name.split(".").at(-1)?.toUpperCase() ?? "",
  status: "ready",
  size_gb: 1,
  ...extra,
});
const person = (name: string, ...files: GenomeFile[]): Person => ({ id: name, name, files });
const evidence = (value: string) => ({ value, method: "chrX/chrY depth", confidence: "medium", declared: false });
function analysis(op: string) {
  const found = analyses.find((recipe) => recipe.op === op);
  assert.ok(found);
  return found;
}

test("#1993: Y batches refuse female Library evidence and show the unknown-sex warning", () => {
  const people = [
    person("Known female", file("best.bam", { y_sex_evidence: evidence("Female"), readiness: { index: "present" } })),
    person("Known male", file("male.bam", { y_sex_evidence: evidence("Male"), readiness: { index: "present" } })),
    person(
      "Disagreeing files",
      file("calls.vcf", { y_sex_evidence: evidence("Female") }),
      file("usable.bam", { y_sex_evidence: evidence("Male"), readiness: { index: "present" } })
    ),
    person("Unknown", file("unknown.cram", { readiness: { index: "present" } })),
  ];
  const rows = new Map(analysisPeople(analysis("lineage/y"), people).map((row) => [row.person.name, row]));
  assert.equal(rows.get("Known female")?.source, undefined);
  assert.match(rows.get("Known female")?.reason ?? "", /female/);
  assert.ok(rows.get("Known male")?.source);
  assert.equal(rows.get("Known male")?.warning, undefined);
  assert.equal(rows.get("Disagreeing files")?.source?.name, "usable.bam");
  assert.ok(rows.get("Unknown")?.source);
  assert.match(rows.get("Unknown")?.warning ?? "", /unknown/);
});

test("#1993: batch recipes prefer usable higher-information files and explain a missing index", () => {
  const reads = file("reads.bam", { readiness: { index: "missing" } });
  const kit = file("raw.txt", { tag: "RAW" });
  const [unindexed] = analysisPeople(analysis("info/coverage-sample"), [person("Fixture", reads, kit)]);
  assert.ok(unindexed);
  assert.equal(unindexed.source, undefined);
  assert.match(unindexed.reason, /index/);
  const local = file("reads.cram", { readiness: { index: "present" } });
  const [ready] = analysisPeople(analysis("ancestry/admixture"), [person("Fixture", reads, kit, local)]);
  assert.equal(ready?.source?.file.id, local.id);
  const [kitOnly] = analysisPeople(analysis("ancestry/admixture"), [person("Fixture", reads, kit)]);
  assert.equal(kitOnly?.source?.file.id, kit.id);
});

test("#1993: a result is skipped only with a current receipt for the same source and recipe", () => {
  const recipe = analysis("ancestry/admixture");
  const [row] = analysisPeople(recipe, [person("Fixture", file("reads.bam"))]);
  assert.ok(row);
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
    ready: true,
    diagnostics: [],
    steps: [],
    uncertainty: [],
    output_bytes: 10,
    temp_bytes: 0,
    memory_bytes: null,
    download_bytes: null,
    wall_time_class: "under_hour",
  };
  const totals = analysisTotals([
    known,
    { ...known, output_bytes: 20, temp_bytes: null, wall_time_class: "one_to_four_hours" },
    undefined,
  ]);
  assert.deepEqual(totals.output, { known: 30, count: 2, unknown: 1 });
  assert.deepEqual(totals.temp, { known: 0, count: 1, unknown: 2 });
  assert.deepEqual(totals.time, { lower: 1, upper: 5, count: 2, unknown: 1 });
});

test("#2110: an uninstalled catalog FASTA doesn't block BAM coverage or Y, or replace a confirmed local FASTA", () => {
  const unconfirmed: Estimate = {
    ready: true,
    diagnostics: [{ code: "reference_unconfirmed", message: "No local FASTA" }],
    steps: [],
    uncertainty: [],
    output_bytes: null,
    temp_bytes: null,
    memory_bytes: null,
    download_bytes: null,
  };
  for (const [op, format, needs] of [
    ["info/coverage-sample", "bam", false],
    ["lineage/y", "bam", false],
    ["info/coverage-sample", "cram", true],
    ["lineage/y", "vcf", true],
    ["ancestry/admixture", "bam", true],
  ] as const) {
    const recipe = analysis(op);
    const [choice] = analysisPeople(recipe, [
      person(
        "Fixture",
        file(`genome.${format}`, { ref: "catalog", readiness: { index: "present", catalog_reference: "missing" } })
      ),
    ]);
    assert.ok(choice?.source);
    assert.equal(missingGenome(recipe, choice, unconfirmed), needs ? "catalog" : undefined);
    assert.equal(missingGenome(recipe, choice, { ...unconfirmed, diagnostics: [] }), undefined);
  }
});

test("#2110: a higher-ranked arrival doesn't invalidate the reviewed source, but a new female fact does", () => {
  const recipe = analysis("lineage/y");
  const original = file("z.bam", { generation: "initial", readiness: { index: "present" } });
  const owner = person("Fixture", original);
  const [reviewed] = analysisPeople(recipe, [owner]);
  assert.ok(reviewed);
  const item = analysisItem(recipe, reviewed);
  assert.ok(item);
  const newcomer = file("a.bam", { readiness: { index: "present" } });
  const changed = { ...owner, files: [newcomer, original] };
  assert.equal(analysisPeople(recipe, [changed])[0]?.source?.name, "a.bam");
  assert.equal(currentAnalysisSource(recipe, changed, item), true);
  assert.equal(currentAnalysisSource(recipe, { ...changed, files: [newcomer] }, item), false);
  assert.equal(
    currentAnalysisSource(
      recipe,
      { ...changed, files: [{ ...newcomer, y_sex_evidence: evidence("Female") }, original] },
      item
    ),
    true
  );
  assert.equal(
    currentAnalysisSource(
      recipe,
      { ...changed, files: [newcomer, { ...original, y_sex_evidence: evidence("Female") }] },
      item
    ),
    false
  );
  assert.equal(
    currentAnalysisSource(recipe, { ...changed, files: [{ ...original, generation: "replaced" }] }, item),
    false
  );
});

test("#2110: consent discloses destinations, known bytes, unknown sizes and a Low override", () => {
  const first = {
    mode: "low" as const,
    origins: ["https://public.example"],
    files: ["panel.npz"],
    folders: ["/fixtures/panel"],
    downloadBytes: 120,
  };
  const second = {
    ...first,
    mode: "full" as const,
    files: ["genome.fa"],
    folders: ["/fixtures/genomes"],
    downloadBytes: 210,
  };
  const known = downloadDisclosure([first, second]);
  assert.match(known, /330 bytes/);
  assert.match(known, /panel\.npz from https:\/\/public\.example.*\/fixtures\/panel/);
  assert.match(known, /genome\.fa.*\/fixtures\/genomes/);
  assert.match(known, /Network mode is Low.*once/);
  assert.match(downloadDisclosure([first, { ...second, downloadBytes: null }]), /120 bytes.*size unknown for 1/);
});

test("#2110: shared outcome headlines report measured values and leave absent results blank", () => {
  const headline = (op: string, metrics: Record<string, unknown>) => resultHeadline({ op, result: { metrics } });
  assert.equal(headline("lineage/y", { haplogroup: "R-M269" }), "Y haplogroup: R-M269");
  assert.equal(
    headline("lineage/y", {
      haplogroup: "R-M269",
      path_derived_markers: 5,
      path_ancestral_markers: 3,
      qc1_score: 1,
    }),
    "Y haplogroup: R-M269 · Few supporting markers"
  );
  assert.equal(headline("lineage/mt", { haplogroup: "H1" }), "mtDNA haplogroup: H1");
  assert.equal(
    headline("ancestry/admixture", { ancestry_k7_a: 0.21, ancestry_k7_b: 0.64, ancestry_k7_a_upper: 0.75 }),
    "Top component: b (64%)"
  );
  assert.equal(headline("info/coverage-sample", { ard_mapped: 27.1 }), "27.1× mean depth");
  assert.equal(headline("info/calculate-coverage", { ard_mapped: 0.0083 }), "<0.1× mean depth");
  assert.equal(headline("lineage/y", {}), undefined);
});

test("#2223: batch analyses skip online-only files with a make-available-first reason", () => {
  const people = [
    person("Cloud only", file("cloud.bam", { status: "online_only" })),
    person(
      "Mixed",
      file("cloud.bam", { status: "online_only" }),
      file("local.bam", { status: "ready", readiness: { index: "present" } })
    ),
  ];
  const rows = new Map(analysisPeople(analysis("info/coverage-sample"), people).map((row) => [row.person.name, row]));
  assert.equal(rows.get("Cloud only")?.source, undefined);
  assert.equal(rows.get("Cloud only")?.reason, "Make cloud.bam available on this device first.");
  assert.equal(rows.get("Mixed")?.source?.name, "local.bam");
});
