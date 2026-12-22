import assert from "node:assert/strict";
import test from "node:test";
import { sequencingGroups } from "../src/coverage/sequencing-details.ts";
import type { SavedResult } from "../src/guided/saved-results-fetch.ts";

const job: SavedResult = {
  id: "coverage",
  op: "qc/coverage",
  status: "succeeded",
  result: {
    details: {
      file_origin: {
        machine: "Illumina NovaSeq",
        machine_source: "read_name",
        read_length: 150,
        paired: true,
        insert_size: 350,
        reference: "hs38DH",
      },
      alignment_health: { quality_levels: 4 },
      sex_inference_version: 7,
      chromosomes: [{ "Seq Name": "Total", "Model N Len": "1000", "Breadth Coverage": "~99.25%" }],
    },
    metrics: {
      reads_raw_m: 600,
      gbases_raw: 90,
      ard_mapped: 30,
      duplicates_marked: true,
      duplicate_pct: 0,
      sex: "Female",
      sex_confidence: "high",
    },
  },
};
const values = (input: Parameters<typeof sequencingGroups>[0]) =>
  Object.fromEntries(sequencingGroups(input).flatMap(({ facts }) => facts.map(({ label, value }) => [label, value])));

test("SequencingDetails maps stored origin, segment yield, N bases, coverage, quality and sex", () => {
  assert.deepEqual(values({ job }), {
    "Likely sequencer (estimate)": "Illumina NovaSeq",
    "Average read length": "150 bp",
    "Read layout": "Paired-end",
    "Average insert size": "350 bp",
    "Read segments": "600,000,000",
    Gigabases: "90",
    Reference: "hs38DH",
    "Reference N bases": "1,000",
    "Mean depth": "30×",
    "Bases covered": "≈ 99.25%",
    "Duplicate marking": "≈ 0%",
    "Base quality values": "4 levels (binned)",
    "Biological sex (estimate)": "Female",
  });
});

test("SequencingDetails hides missing placeholders, invalid numbers and empty groups", () => {
  assert.deepEqual(sequencingGroups({}), []);
  assert.deepEqual(
    values({
      job: {
        id: "a",
        op: "inspect",
        status: "succeeded",
        result: {
          metrics: { sequencer: "Unknown", avg_read_len: 0, gbases_raw: NaN, reads_raw_m: -1, sex: "Unknown" },
          details: { alignment_health: { quality_levels: 0 } },
        },
      },
    }),
    {}
  );
});

test("SequencingDetails keeps normalized summary authoritative and does not invent regional depth or sex", () => {
  const summary = { job_id: "coverage", scope: "region" as const, sampled: true, chromosomes: [] };
  const facts = values({ job, summary, depth: 45 });
  assert.equal(facts["Mean depth"], undefined);
  assert.equal(facts["Bases covered"], undefined);
  assert.equal(facts["Biological sex (estimate)"], undefined);
  assert.equal(
    values({
      job,
      summary: { ...summary, scope: "whole_file", mean_depth: 0, depth_method: "sampled_windows", paired: false },
    })["Mean depth"],
    "≈ 0×"
  );
});

test("SequencingDetails supports legacy receipts without confusing segments with read pairs", () => {
  const facts = values({
    job: {
      id: "legacy",
      op: "inspect",
      status: "succeeded",
      result: {
        details: {
          sequencer: "ONT",
          avg_read_len: 12000,
          is_paired: false,
          avg_insert_size: 12000,
          metrics: { reads_raw_m: 0.25, gbases_raw: 3 },
          alignment_health: { duplicates_marked: false, quality_levels: 40 },
        },
      },
    },
  });
  assert.equal(facts["Likely sequencer (estimate)"], "ONT");
  assert.equal(facts["Read segments"], "250,000");
  assert.equal(facts["Read layout"], "Single-end");
  assert.equal(facts["Average insert size"], undefined);
  assert.equal(facts["Duplicate marking"], "Not marked");
  assert.equal(facts["Base quality values"], "40 levels (full resolution)");
});

test("SequencingDetails shows insert-only receipts and hides missing reference N counts", () => {
  const job: SavedResult = {
    id: "insert",
    op: "inspect",
    status: "succeeded",
    result: {
      details: { file_origin: { insert_size: 325 }, chromosomes: [{ "Seq Name": "Total", "Model N Len": "" }] },
    },
  };
  assert.deepEqual(values({ job }), { "Average insert size": "325 bp" });
});

test("SequencingDetails never backfills sex evidence rejected by a summary", () => {
  const summary = { job_id: job.id, scope: "whole_file" as const, sampled: false, chromosomes: [] };
  assert.equal(values({ job, summary })["Biological sex (estimate)"], undefined);
  assert.equal(values({ job, showSex: false })["Biological sex (estimate)"], undefined);
  for (const [version, confidence] of [
    [6, "high"],
    [7, "low"],
    [undefined, "medium"],
  ]) {
    const invalid = structuredClone(job);
    invalid.result = {
      details: { sex_inference_version: version },
      metrics: { sex: "Female", sex_confidence: confidence },
    };
    assert.equal(values({ job: invalid })["Biological sex (estimate)"], undefined);
  }
  const disagreeing = structuredClone(job);
  if (!disagreeing.result?.details) throw new Error("Missing fixture details");
  disagreeing.result.details.sex_call = ["Male", "chrX/chrY depth", "high"];
  assert.equal(values({ job: disagreeing })["Biological sex (estimate)"], undefined);
  for (const method of ["", "non-PAR measurement unavailable"]) {
    const invalid = structuredClone(job);
    invalid.result = { ...invalid.result, metrics: { ...invalid.result?.metrics, sex_method: method } };
    assert.equal(values({ job: invalid })["Biological sex (estimate)"], undefined);
  }
});

test("SequencingDetails marks sampled yield and uses the depth source's estimate flag", () => {
  assert.equal(values({ job, depth: 45, estimated: true })["Mean depth"], "30×");
  const sampled = structuredClone(job);
  if (!sampled.result?.details) throw new Error("Missing fixture details");
  sampled.result.details.depth_method = "depth of sampled 1 kb windows / effective genome length";
  const facts = values({ job: sampled, estimated: false });
  assert.equal(facts["Mean depth"], "≈ 30×");
  assert.equal(facts.Gigabases, "≈ 90");
  assert.equal(values({ depth: 0, estimated: true })["Mean depth"], "≈ 0×");
  assert.equal(
    values({
      job: sampled,
      summary: {
        job_id: job.id,
        scope: "whole_file",
        sampled: false,
        chromosomes: [],
        mean_depth: 40,
        depth_method: "read_counts",
      },
    })["Mean depth"],
    "40×"
  );
});

test("SequencingDetails separates coverage measurements from the origin receipt and retains platform", () => {
  const originJob: SavedResult = {
    id: "inspect",
    op: "inspect",
    status: "succeeded",
    result: {
      details: { file_origin: { machine: "NovaSeq", platform: "illumina", paired: true, read_length: 150 } },
    },
  };
  const facts = values({ job, originJob });
  assert.equal(facts["Likely sequencer (estimate)"], "NovaSeq");
  assert.equal(facts.Platform, "Illumina");
  assert.equal(facts["Read segments"], "600,000,000");
  assert.equal(facts["Reference N bases"], "1,000");
  assert.equal(facts["Bases covered"], "≈ 99.25%");
  assert.equal(values({ job, showReference: false }).Reference, undefined);
});

test("SequencingDetails limits tooltip labels and uses shared glossary definitions", () => {
  const facts = sequencingGroups({ job }).flatMap(({ facts }) => facts);
  for (const label of ["Average read length", "Read layout", "Gigabases", "Average insert size", "Bases covered"]) {
    assert.equal(facts.find((fact) => fact.label === label)?.term, undefined);
  }
  for (const [label, term] of [
    ["Mean depth", "depth"],
    ["Reference", "reference"],
  ]) {
    const fact = facts.find((fact) => fact.label === label);
    assert.equal(fact?.term, term);
    assert.equal(fact?.explanation, undefined);
  }
});
