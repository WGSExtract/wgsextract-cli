import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../src/locale.ts";
import {
  dedupeSavedResults,
  extractFastqcSummary,
  extractVcfQcSummary,
  matchFileJobs,
  savedResultTitle,
} from "../src/routes/library/file-detail.ts";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile } from "../src/library.ts";

test("#2751: extractFastqcSummary reads R1 primary metrics and R2 r2_* metrics with standalone fallback", () => {
  const pairedJob = {
    result: {
      metrics: {
        total_sequences: 1_250_000,
        modules_pass: 9,
        modules_warn: 2,
        modules_fail: 0,
        r2_total_sequences: 980_000,
        r2_modules_pass: 10,
        r2_modules_warn: 1,
        r2_modules_fail: 0,
      },
      outputs: [{ path: "/data/sample_R1_fastqc.html", role: "fastqc_report_html" }],
    },
  };
  assert.deepEqual(extractFastqcSummary(pairedJob, "r1"), {
    totalSequences: 1_250_000,
    pass: 9,
    warn: 2,
    fail: 0,
    hasReport: true,
  });
  assert.deepEqual(extractFastqcSummary(pairedJob, "r2"), {
    totalSequences: 980_000,
    pass: 10,
    warn: 1,
    fail: 0,
    hasReport: true,
  });

  const standaloneR2Job = {
    result: {
      metrics: {
        total_sequences: 500_000,
        modules_pass: 11,
        modules_warn: 0,
        modules_fail: 0,
      },
      outputs: [],
    },
  };
  assert.deepEqual(extractFastqcSummary(standaloneR2Job, "r2"), {
    totalSequences: 500_000,
    pass: 11,
    warn: 0,
    fail: 0,
    hasReport: false,
  });
});

test("#2751: extractVcfQcSummary preserves finite nonnegative ts_tv including zero", () => {
  assert.deepEqual(
    extractVcfQcSummary({
      result: {
        metrics: { samples: 1, records: 12, snps: 4, indels: 8, ts_tv: 0 },
        outputs: [{ path: "/data/stats.txt" }],
      },
    }),
    { samples: 1, variants: 12, snps: 4, indels: 8, tstv: 0, hasReport: false }
  );
  assert.equal(
    extractVcfQcSummary({
      result: { metrics: { ts_tv: -1 }, outputs: [] },
    }).tstv,
    undefined
  );
});

test("#2751: matchFileJobs rejects path-only succeeded jobs after replacement while keeping active work and lineage-verified jobs", () => {
  const file: GenomeFile = {
    id: "file-current",
    name: "sample.cram",
    tag: "CRAM",
    path: "/data/sample.cram",
    location: "/data/sample.cram",
    size_gb: 12,
    status: "ready",
    coverage: {
      job_id: "job-cov-verified",
      scope: "whole_file",
      mean_depth: 30,
      mapped_pct: 99,
      sampled: false,
      chromosomes: [],
    },
  };
  const derived: GenomeFile = {
    id: "file-derived",
    name: "sample.vcf.gz",
    tag: "VCF",
    size_gb: 0.2,
    status: "ready",
    job: "job-derived-verified",
    source_ids: ["file-current"],
    person_sources_complete: true,
  };
  const jobs: Job[] = [
    {
      id: "job-stale-path-only",
      op: "lineage/mt",
      status: "succeeded",
      created: "2026-12-10T08:00:00Z",
      finished: "2026-12-10T08:01:00Z",
      inputs: { paths: ["/data/sample.cram"] },
    },
    {
      id: "job-active-running",
      op: "call/small",
      status: "running",
      created: "2026-12-14T09:00:00Z",
      started: "2026-12-14T09:00:01Z",
      inputs: { paths: ["/data/sample.cram"] },
    },
    {
      id: "job-cov-verified",
      op: "info/calculate-coverage",
      status: "succeeded",
      created: "2026-12-14T08:00:00Z",
      finished: "2026-12-14T08:05:00Z",
      inputs: { paths: ["/data/sample.cram"] },
    },
    {
      id: "job-derived-verified",
      op: "call/all",
      status: "succeeded",
      created: "2026-12-14T08:10:00Z",
      finished: "2026-12-14T08:20:00Z",
      inputs: { paths: ["/data/sample.cram"] },
    },
  ];
  const matched = matchFileJobs(jobs, [file], [file, derived]);
  assert.deepEqual(
    matched.map(({ id }) => id),
    ["job-active-running", "job-derived-verified", "job-cov-verified"]
  );
});

test("#2751: savedResultTitle uses localized jobTitle without hardcoded English conversion suffix", (t) => {
  t.after(() => setLocale("en"));
  setLocale("de");
  const title = savedResultTitle({ op: "bam/to-cram" });
  assert.equal(title.toLowerCase().includes("conversion"), false);
  assert.ok(title.length > 0);
});

test("#2751: dedupeSavedResults deduplicates by id and sorts newest finished first", () => {
  const older = { id: "j1", op: "info", status: "succeeded", finished: "2026-12-14T08:00:00Z" };
  const newer = { id: "j2", op: "qc/vcf", status: "succeeded", finished: "2026-12-14T09:00:00Z" };
  const result = dedupeSavedResults([
    { state: "ready", jobs: [older, newer] },
    { state: "ready", jobs: [older] },
    { state: "checking" },
  ]);
  assert.deepEqual(
    result.map(({ id }) => id),
    ["j2", "j1"]
  );
});
