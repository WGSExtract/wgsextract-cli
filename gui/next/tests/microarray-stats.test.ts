import assert from "node:assert/strict";
import test from "node:test";
import type { SavedResult } from "../src/guided/saved-results.svelte.ts";
import type { GenomeFile } from "../src/library.ts";
import {
  extractMicroarrayStatsSummary,
  isDetailedChipJob,
  latestMicroarrayStatsJob,
  type ChipStatsJob,
} from "../src/routes/library/microarray-stats.ts";
import { recipeErrors } from "../src/tools/recipes.ts";
import { inspectionFacts } from "../src/tools/result-readers.ts";
import type { InputSchema } from "../src/tools/schema.ts";

function makeRawFile(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: "raw-1",
    name: "23andme_v5.zip",
    tag: "RAW",
    size_gb: 0.008,
    status: "ready",
    path: "/data/toni/23andme_v5.zip",
    ...overrides,
  };
}

test("isDetailedChipJob distinguishes detailed microarray/identify results from quick detection or list-only runs", () => {
  const detailed: ChipStatsJob = {
    id: "j-det",
    op: "microarray/identify",
    status: "succeeded",
    created: "2026-12-13T10:00:00Z",
    result: {
      metrics: { probes: 638463, nocalls: 6400, build: "hg19", inferred_sex: "Female" },
      details: { vendor_version: "23andMe v5", totals: { num_probes: 638463, nocalls: 6400 } },
      outputs: [{ path: "/data/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" }],
    },
  };
  const quickDetect: ChipStatsJob = {
    id: "j-quick",
    op: "microarray/identify",
    status: "succeeded",
    created: "2026-12-13T10:05:00Z",
    result: { metrics: { markers: 638463, revision: "23andme_v5" }, details: { confidence: 0.99 } },
  };
  const listOnly: ChipStatsJob = {
    id: "j-list",
    op: "microarray/identify",
    status: "succeeded",
    created: "2026-12-13T10:06:00Z",
    result: { metrics: { revisions: 82 }, details: { revisions: [] } },
  };

  assert.equal(isDetailedChipJob(detailed), true);
  assert.equal(isDetailedChipJob(quickDetect), false);
  assert.equal(isDetailedChipJob(listOnly), false);
  assert.equal(isDetailedChipJob({ ...detailed, status: "failed" }), false);
});

test("extractMicroarrayStatsSummary extracts chip, normalized build, build_source qualification, markers, call rate, sex, and HTML output", () => {
  const verified = extractMicroarrayStatsSummary({
    id: "j-det",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T10:01:00Z",
    result: {
      metrics: { probes: 1000, nocalls: 15, build: "hg19", inferred_sex: "Female", revision: "23andme_v5" },
      details: {
        vendor_version: "23andMe v5",
        build_source: "detected revision",
        totals: { num_probes: 1000, nocalls: 15 },
      },
      outputs: [
        { path: "/data/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" },
        { path: "/data/toni/WGSEv6/known_chips.html", role: "chip_list_html" },
      ],
    },
  });

  assert.equal(verified.chip, "23andMe v5");
  assert.equal(verified.build, "GRCh37");
  assert.equal(verified.buildAssumed, undefined);
  assert.equal(verified.markers, 1000);
  assert.equal(verified.callRate, 0.985);
  assert.equal(verified.sex, "Female");
  assert.equal(verified.htmlOutput?.role, "raw_info_html");

  const assumed = extractMicroarrayStatsSummary({
    id: "j-assumed",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T10:02:00Z",
    result: {
      metrics: { probes: 500, nocalls: 5, build: "GRCh37" },
      details: {
        build: "GRCh37",
        build_source: "assumed default (no build detected or declared)",
        totals: { num_probes: 500, nocalls: 5 },
      },
    },
  });
  assert.equal(assumed.build, "GRCh37");
  assert.equal(assumed.buildAssumed, true);
});

test("latestMicroarrayStatsJob picks the newest fingerprint-verified detailed saved job for the selected file", () => {
  const fileA = makeRawFile({ id: "a", name: "23andme_v5.zip", path: "/data/toni/23andme_v5.zip" });
  const fileB = makeRawFile({ id: "b", name: "myheritage_v2.zip", path: "/data/toni/myheritage_v2.zip" });

  const olderSaved: SavedResult = {
    id: "job-old",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T09:00:00Z",
    result: { metrics: { probes: 500, nocalls: 10 } },
  };
  const newerSaved: SavedResult = {
    id: "job-new",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T10:01:00Z",
    result: { metrics: { probes: 638463, nocalls: 6400 } },
  };
  const quickSaved: SavedResult = {
    id: "job-quick",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T11:00:00Z",
    result: { metrics: { markers: 638463, revision: "23andme_v5" } },
  };
  const otherFileSaved: SavedResult = {
    id: "job-b",
    op: "microarray/identify",
    status: "succeeded",
    finished: "2026-12-13T11:01:00Z",
    result: { metrics: { probes: 700000, nocalls: 7000 } },
  };

  const saved = [
    { file: fileA, job: olderSaved },
    { file: fileA, job: newerSaved },
    { file: fileA, job: quickSaved },
    { file: fileB, job: otherFileSaved },
  ];

  assert.equal(latestMicroarrayStatsJob(fileA, saved)?.id, "job-new");
  assert.equal(latestMicroarrayStatsJob(fileB, saved)?.id, "job-b");
  assert.equal(latestMicroarrayStatsJob(fileA, []), undefined);
});

test("inspectionFacts preserves scalar metrics when details contains an array with the same key", () => {
  const facts = Object.fromEntries(
    inspectionFacts(
      { probes: 120, revisions: 82, build: "hg19" },
      { file: "sample.txt", build: "GRCh37", revisions: [{ id: "23andme_v5" }], totals: { num_probes: 120 } }
    )
  );
  assert.deepEqual(facts, {
    probes: 120,
    revisions: 82,
    build: "GRCh37",
    file: "sample.txt",
  });
});

test("recipeErrors allows microarray/identify with detailed+list when input is present and requires input when detailed is set", () => {
  const schema: InputSchema = {
    properties: {
      input: { type: ["string", "null"], format: "path" },
      detailed: { type: "boolean", default: false },
      list_revisions: { type: "boolean", default: false },
    },
  };
  assert.equal(recipeErrors("microarray/identify", "chip-info", schema, { list_revisions: true }).input, undefined);
  assert.ok(recipeErrors("microarray/identify", "chip-info", schema, { detailed: true, list_revisions: true }).input);
  assert.equal(
    recipeErrors("microarray/identify", "chip-info", schema, {
      input: "/data/toni/23andme.zip",
      detailed: true,
      list_revisions: true,
    }).input,
    undefined
  );
});
