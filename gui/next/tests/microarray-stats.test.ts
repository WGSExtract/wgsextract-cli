import assert from "node:assert/strict";
import test from "node:test";
import type { SavedResult } from "../src/guided/saved-results.svelte.ts";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile } from "../src/library.ts";
import {
  extractMicroarrayStatsSummary,
  isDetailedChipJob,
  latestMicroarrayStatsJob,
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

test("isDetailedChipJob distinguishes detailed info/chip results from quick detection or list-only runs", () => {
  const detailed: Job = {
    id: "j-det",
    op: "info/chip",
    status: "succeeded",
    created: "2026-12-13T10:00:00Z",
    result: {
      metrics: { probes: 638463, nocalls: 6400, build: "hg19", inferred_sex: "Female" },
      details: { vendor_version: "23andMe v5", totals: { num_probes: 638463, nocalls: 6400 } },
      outputs: [{ path: "/data/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" }],
    },
  };
  const quickDetect: Job = {
    id: "j-quick",
    op: "info/chip",
    status: "succeeded",
    created: "2026-12-13T10:05:00Z",
    result: { metrics: { markers: 638463, revision: "23andme_v5" }, details: { confidence: 0.99 } },
  };
  const listOnly: Job = {
    id: "j-list",
    op: "info/chip",
    status: "succeeded",
    created: "2026-12-13T10:06:00Z",
    result: { metrics: { revisions: 82 }, details: { revisions: [] } },
  };

  assert.equal(isDetailedChipJob(detailed), true);
  assert.equal(isDetailedChipJob(quickDetect), false);
  assert.equal(isDetailedChipJob(listOnly), false);
  assert.equal(isDetailedChipJob({ ...detailed, status: "failed" }), false);
});

test("extractMicroarrayStatsSummary extracts chip, normalized build, markers, call rate, sex, and HTML output", () => {
  const summary = extractMicroarrayStatsSummary({
    id: "j-det",
    op: "info/chip",
    status: "succeeded",
    finished: "2026-12-13T10:01:00Z",
    result: {
      metrics: { probes: 1000, nocalls: 15, build: "hg19", inferred_sex: "Female", revision: "23andme_v5" },
      details: {
        vendor_version: "23andMe v5",
        totals: { num_probes: 1000, nocalls: 15 },
      },
      outputs: [
        { path: "/data/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" },
        { path: "/data/toni/WGSEv6/known_chips.html", role: "chip_list_html" },
      ],
    },
  });

  assert.equal(summary.chip, "23andMe v5");
  assert.equal(summary.build, "GRCh37");
  assert.equal(summary.markers, 1000);
  assert.equal(summary.callRate, 0.985);
  assert.equal(summary.sex, "Female");
  assert.equal(summary.htmlOutput?.role, "raw_info_html");
});

test("latestMicroarrayStatsJob picks the newest detailed job for the selected file across saved and live jobs", () => {
  const fileA = makeRawFile({ id: "a", name: "23andme_v5.zip", path: "/data/toni/23andme_v5.zip" });
  const fileB = makeRawFile({ id: "b", name: "myheritage_v2.zip", path: "/data/toni/myheritage_v2.zip" });

  const olderSaved: SavedResult = {
    id: "job-old",
    op: "info/chip",
    status: "succeeded",
    finished: "2026-12-13T09:00:00Z",
    result: { metrics: { probes: 500, nocalls: 10 } },
  };
  const newerLive: Job = {
    id: "job-new",
    op: "info/chip",
    status: "succeeded",
    created: "2026-12-13T10:00:00Z",
    finished: "2026-12-13T10:01:00Z",
    inputs: { paths: ["/data/toni/23andme_v5.zip"] },
    result: { metrics: { probes: 638463, nocalls: 6400 } },
  };
  const otherFileJob: Job = {
    id: "job-b",
    op: "info/chip",
    status: "succeeded",
    created: "2026-12-13T11:00:00Z",
    finished: "2026-12-13T11:01:00Z",
    inputs: { paths: ["/data/toni/myheritage_v2.zip"] },
    result: { metrics: { probes: 700000, nocalls: 7000 } },
  };

  const liveMap = new Map<string, Job>([
    [newerLive.id, newerLive],
    [otherFileJob.id, otherFileJob],
  ]);

  assert.equal(latestMicroarrayStatsJob(fileA, [{ file: fileA, job: olderSaved }], liveMap)?.id, "job-new");
  assert.equal(latestMicroarrayStatsJob(fileB, [{ file: fileA, job: olderSaved }], liveMap)?.id, "job-b");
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

test("recipeErrors allows info/chip with detailed+list when input is present and requires input when detailed is set", () => {
  const schema: InputSchema = {
    properties: {
      input: { type: ["string", "null"], format: "path" },
      detailed: { type: "boolean", default: false },
      list_revisions: { type: "boolean", default: false },
    },
  };
  assert.equal(recipeErrors("info/chip", "chip-info", schema, { list_revisions: true }).input, undefined);
  assert.ok(recipeErrors("info/chip", "chip-info", schema, { detailed: true, list_revisions: true }).input);
  assert.equal(
    recipeErrors("info/chip", "chip-info", schema, {
      input: "/data/toni/23andme.zip",
      detailed: true,
      list_revisions: true,
    }).input,
    undefined
  );
});
