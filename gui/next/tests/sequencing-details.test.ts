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
      chromosomes: [{ "Seq Name": "Total", "Model N Len": "1000", "Breadth Coverage": "~99.25%" }],
    },
    metrics: {
      reads_raw_m: 600,
      gbases_raw: 90,
      ard_mapped: 30,
      duplicates_marked: true,
      duplicate_pct: 0,
      sex: "Female",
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
    "Duplicate marking": "0%",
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
