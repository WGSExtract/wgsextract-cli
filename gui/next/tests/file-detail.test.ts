import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../src/locale.ts";
import {
  canLaunchQualityCard,
  dedupeSavedResults,
  extractDfastaInfoSummary,
  extractFastqcSummary,
  extractVcfQcSummary,
  fileFormatBadge,
  matchFileJobs,
  qualityCardExtraParams,
  resolveFastqcRole,
  savedResultTitle,
} from "../src/routes/library/file-detail.ts";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile } from "../src/library.ts";

test("#2751: extractFastqcSummary determines role from receipt inputs/params, handles unlisted R1, and never falls back to R1 when r2_* metrics are missing", () => {
  const r1Path = "/data/sample_R1.fastq.gz";
  const r2Path = "/data/sample_R2.fastq.gz";

  const pairedJob = {
    params: { input: r1Path, r2: r2Path },
    result: {
      inputs: [
        { path: r1Path, role: "input" },
        { path: r2Path, role: "fastq_r2" },
      ],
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
  assert.equal(resolveFastqcRole(pairedJob, r1Path), "r1");
  assert.equal(resolveFastqcRole(pairedJob, r2Path), "r2");
  assert.deepEqual(extractFastqcSummary(pairedJob, r1Path), {
    totalSequences: 1_250_000,
    pass: 9,
    warn: 2,
    fail: 0,
    hasReport: true,
  });
  // Works identically even if R1 is unlisted from the library, because role comes from the receipt.
  assert.deepEqual(extractFastqcSummary(pairedJob, r2Path), {
    totalSequences: 980_000,
    pass: 10,
    warn: 1,
    fail: 0,
    hasReport: true,
  });

  // Paired receipt missing r2_* metrics must leave R2 metrics absent, never copying R1's counts.
  const pairedMissingR2Metrics = {
    params: { input: r1Path, r2: r2Path },
    result: {
      inputs: [
        { path: r1Path, role: "input" },
        { path: r2Path, role: "fastq_r2" },
      ],
      metrics: {
        total_sequences: 1_250_000,
        modules_pass: 9,
        modules_warn: 2,
        modules_fail: 0,
      },
      outputs: [{ path: "/data/sample_R1_fastqc.html", role: "fastqc_report_html" }],
    },
  };
  assert.deepEqual(extractFastqcSummary(pairedMissingR2Metrics, r2Path), {
    hasReport: true,
  });

  // Actual single-input receipt run directly on R2 uses primary metrics.
  const singleInputOnR2 = {
    params: { input: r2Path },
    result: {
      inputs: [{ path: r2Path, role: "input" }],
      metrics: {
        total_sequences: 500_000,
        modules_pass: 11,
        modules_warn: 0,
        modules_fail: 0,
      },
      outputs: [],
    },
  };
  assert.equal(resolveFastqcRole(singleInputOnR2, r2Path), "r1");
  assert.deepEqual(extractFastqcSummary(singleInputOnR2, r2Path), {
    totalSequences: 500_000,
    pass: 11,
    warn: 0,
    fail: 0,
    hasReport: false,
  });
});

test("#2751: canLaunchQualityCard requires both mates of a FASTQ pair to be ready with usable local paths", () => {
  const readyR1: GenomeFile = {
    id: "r1",
    name: "sample_R1.fastq.gz",
    tag: "FASTQ",
    path: "/data/sample_R1.fastq.gz",
    size_gb: 5,
    status: "ready",
  };
  const readyR2: GenomeFile = {
    id: "r2",
    name: "sample_R2.fastq.gz",
    tag: "FASTQ",
    path: "/data/sample_R2.fastq.gz",
    size_gb: 5,
    status: "ready",
  };
  const beingMadeR2: GenomeFile = { ...readyR2, status: "being_made" };
  const missingPathR2: GenomeFile = { ...readyR2, path: undefined };
  const uncompressedR2: GenomeFile = { ...readyR2, readiness: { fastq_uncompressed: true } };
  const onlineOnlyR2: GenomeFile = { ...readyR2, status: "online_only" };

  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: readyR2,
      installed: true,
      remote: false,
    }),
    true
  );
  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: beingMadeR2,
      installed: true,
      remote: false,
    }),
    false
  );
  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: missingPathR2,
      installed: true,
      remote: false,
    }),
    false
  );
  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: uncompressedR2,
      installed: true,
      remote: false,
    }),
    false
  );
  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: onlineOnlyR2,
      installed: true,
      remote: false,
    }),
    false
  );
  assert.equal(
    canLaunchQualityCard({ kind: "fastqc", file: readyR1, inputFile: readyR1, installed: true, remote: false }),
    true
  );
  assert.equal(
    canLaunchQualityCard({
      kind: "fastqc",
      file: readyR1,
      inputFile: readyR1,
      mate: readyR2,
      installed: true,
      remote: true,
    }),
    false
  );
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

test("#2751: matchFileJobs rejects path-only and stale active_job succeeded jobs while keeping active work and lineage-verified jobs", () => {
  const file: GenomeFile = {
    id: "file-current",
    name: "sample.cram",
    tag: "CRAM",
    path: "/data/sample.cram",
    location: "/data/sample.cram",
    size_gb: 12,
    status: "ready",
    active_job: "job-stale-active-now-succeeded",
    coverage: {
      job_id: "job-cov-verified",
      scope: "whole_file",
      mean_depth: 30,
      mapped_pct: 99,
      sampled: false,
      chromosomes: [],
    },
  };
  const liveActiveFile: GenomeFile = {
    ...file,
    id: "file-live",
    path: undefined,
    location: undefined,
    active_job: "job-live-active-id-only",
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
      id: "job-stale-active-now-succeeded",
      op: "report/make",
      status: "succeeded",
      created: "2026-12-11T08:00:00Z",
      finished: "2026-12-11T08:05:00Z",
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
      id: "job-live-active-id-only",
      op: "reads/realign",
      status: "running",
      created: "2026-12-14T09:05:00Z",
      started: "2026-12-14T09:05:01Z",
    },
    {
      id: "job-cov-verified",
      op: "qc/coverage",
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

  // Provisional active_job DOES still match while the job is actually active (e.g. remote redacted paths).
  const matchedActiveOnly = matchFileJobs(jobs, [liveActiveFile], [liveActiveFile]);
  assert.deepEqual(
    matchedActiveOnly.map(({ id }) => id),
    ["job-live-active-id-only", "job-cov-verified"]
  );
});

test("#2751: savedResultTitle uses localized jobTitle without hardcoded English conversion suffix", (t) => {
  t.after(() => setLocale("en"));
  setLocale("de");
  const title = savedResultTitle({ op: "reads/convert", recipe_selector: "cram" });
  assert.equal(title.toLowerCase().includes("conversion"), false);
  assert.ok(title.length > 0);
});

test("#2751: dedupeSavedResults deduplicates by id and sorts newest finished first", () => {
  const older = { id: "j1", op: "inspect", status: "succeeded", finished: "2026-12-14T08:00:00Z" };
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

test("#2779: fileFormatBadge and extractDfastaInfoSummary handle hFASTA metadata and N-count", () => {
  assert.deepEqual(fileFormatBadge("hFASTA"), { label: "hFASTA", term: "fasta" });
  assert.deepEqual(fileFormatBadge("HFASTA"), { label: "hFASTA", term: "fasta" });
  assert.deepEqual(fileFormatBadge("HFNA"), { label: "hFASTA", term: "fasta" });

  const summary = extractDfastaInfoSummary({
    result: {
      metrics: {
        build: "hg38",
        contig_count: 1,
        total_bases: 16_569,
        called_bases: 16_560,
        unread_bases: 9,
        hom_dels: 2,
        insertions: 1,
        index_state: "present",
        integrity_issues: 0,
      },
      outputs: [{ path: "/data/sample_chrM_hfasta_info.html", role: "hfasta_info_html" }],
    },
  });
  assert.deepEqual(summary, {
    build: "GRCh38",
    contigs: 1,
    totalBases: 16_569,
    calledBases: 16_560,
    unreadBases: 9,
    homDels: 2,
    insertions: 1,
    indexState: "present",
    integrityIssues: 0,
    hasReport: true,
  });

  assert.deepEqual(qualityCardExtraParams("hfasta"), { detailed: true });
  assert.equal(qualityCardExtraParams("dfasta"), undefined);
  assert.deepEqual(
    qualityCardExtraParams("fastqc", {
      id: "r2",
      name: "sample_R2.fastq.gz",
      tag: "FASTQ",
      path: "/data/sample_R2.fastq.gz",
      size_gb: 5,
      status: "ready",
    }),
    { r2: "/data/sample_R2.fastq.gz" }
  );
});
