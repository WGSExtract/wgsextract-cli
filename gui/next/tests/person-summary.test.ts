import assert from "node:assert/strict";
import test from "node:test";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import {
  filterLibraryFiles,
  filterPersonSummaries,
  summarizeBuilds,
  summarizeCoverage,
  summarizeFileTypes,
  summarizePerson,
} from "../src/routes/library/person-summary.ts";

function makeFile(overrides: Partial<GenomeFile> & { id: string; name: string; tag: string }): GenomeFile {
  return {
    size_gb: 1,
    status: "ready",
    ...overrides,
  };
}

function makeJob(overrides: Partial<Job> & { id: string; op: string; status: Job["status"] }): Job {
  return {
    created: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

test("summarizeFileTypes produces compact ordered counts and collapses linked compressed copies", () => {
  const files: GenomeFile[] = [
    makeFile({ id: "kit", name: "dna.txt", tag: "RAW" }),
    makeFile({ id: "fq1", name: "r1.fq.gz", tag: "FASTQ" }),
    makeFile({ id: "fq2", name: "r2.fq.gz", tag: "FASTQ" }),
    makeFile({ id: "fq3", name: "r3.fq.gz", tag: "FASTQ" }),
    makeFile({ id: "vcf", name: "calls.vcf", tag: "VCF", compressed_copy_id: "vcf-gz" }),
    makeFile({ id: "vcf-gz", name: "calls.vcf.gz", tag: "VCF" }),
    makeFile({ id: "cram1", name: "a.cram", tag: "CRAM" }),
    makeFile({ id: "cram2", name: "b.cram", tag: "CRAM" }),
  ];
  assert.equal(summarizeFileTypes(files), "2 CRAM · 1 VCF · 3 FASTQ · 1 microarray");
  assert.equal(
    summarizeFileTypes([
      makeFile({ id: "k1", name: "a.txt", tag: "RAW" }),
      makeFile({ id: "k2", name: "b.txt", tag: "KIT" }),
    ]),
    "2 microarrays"
  );
  assert.equal(summarizeFileTypes([]), "");
});

test("summarizeBuilds normalizes builds and orders alignments before variants and kits", () => {
  const files: GenomeFile[] = [
    makeFile({ id: "k", name: "kit.txt", tag: "RAW", build: "hg19" }),
    makeFile({ id: "v", name: "calls.vcf.gz", tag: "VCF", build: "GRCh38" }),
    makeFile({ id: "a", name: "reads.cram", tag: "CRAM", build: "t2t" }),
    makeFile({ id: "b", name: "other.bam", tag: "BAM", build: "hg38" }),
  ];
  assert.deepEqual(summarizeBuilds(files), ["T2T CHM13", "GRCh38", "GRCh37"]);
  assert.deepEqual(summarizeBuilds([makeFile({ id: "fq", name: "r.fq.gz", tag: "FASTQ" })]), []);
});

test("summarizeCoverage prefers usable measured alignments and skips files being made", () => {
  const files: GenomeFile[] = [
    makeFile({ id: "making", name: "new.cram", tag: "CRAM", status: "being_made", depth: 50 }),
    makeFile({ id: "broken", name: "broken.bam", tag: "BAM", depth: 40, readiness: { index: "missing" } }),
    makeFile({
      id: "measured",
      name: "good.cram",
      tag: "CRAM",
      depth: 28,
      readiness: { coordinate_sorted: true },
      coverage: {
        job_id: "c1",
        scope: "whole_file",
        sampled: true,
        depth_method: "sampled_windows",
        mean_depth: 31.4,
        chromosomes: [],
      },
    }),
  ];
  assert.equal(summarizeCoverage(files), "≈ 31.4×");
  assert.equal(summarizeCoverage([makeFile({ id: "v", name: "calls.vcf", tag: "VCF", depth: 0 })]), undefined);
});

test("summarizePerson tracks running progress, attention badges, quick fixes and filtering", () => {
  const runningJob = makeJob({ id: "j-run", op: "realign", status: "running" });
  const failedJob = makeJob({ id: "j-fail", op: "vcf/snp", status: "failed" });
  const ada: Person = {
    id: "ada",
    name: "Ada Lovelace",
    relationship: "proband",
    files: [
      makeFile({
        id: "f1",
        name: "ada.cram",
        tag: "CRAM",
        build: "hg38",
        depth: 32,
        readiness: { coordinate_sorted: true, index: "missing" },
      }),
    ],
  };
  const gordon: Person = {
    id: "gordon",
    name: "Gordon",
    files: [
      makeFile({
        id: "f2",
        name: "gordon.bam",
        tag: "BAM",
        build: "GRCh37",
        depth: 25,
        readiness: { coordinate_sorted: true },
      }),
      makeFile({ id: "f3", name: "gordon_realigned.cram", tag: "CRAM", status: "being_made", job: "j-run" }),
    ],
  };
  const alex: Person = {
    id: "alex",
    name: "Alex",
    files: [makeFile({ id: "f4", name: "alex.vcf.gz", tag: "VCF", build: "GRCh38" })],
  };

  const context = {
    jobs: new Map([
      [runningJob.id, runningJob],
      [failedJob.id, failedJob],
    ]),
    liveWork: new Map([
      ["gordon", runningJob],
      ["alex", failedJob],
    ]),
    jobProgress: () => undefined,
    progress: { "j-run": { fraction: 0.42 } },
    quickFix: {
      busy: false,
      count: (person?: string) => (person === "ada" ? 1 : 0),
      open: () => {},
    },
  };

  const rows = [ada, gordon, alex].map((person) => summarizePerson(person, context));
  assert.equal(rows[0].statusTone, "needs_fix");
  assert.equal(rows[0].statusLabel, "1 file needs a fix");
  assert.equal(rows[0].quickFixCount, 1);
  assert.equal(rows[0].needsAttention, true);

  assert.equal(rows[1].running, true);
  assert.equal(rows[1].statusTone, "being_made");
  assert.equal(rows[1].work?.progress?.fraction, 0.42);

  assert.equal(rows[2].failedJob, true);
  assert.equal(rows[2].needsAttention, true);
  assert.equal(rows[2].statusTone, "failed");

  assert.deepEqual(
    filterPersonSummaries(rows, "attention", "").map(({ person }) => person.id),
    ["ada", "alex"]
  );
  assert.deepEqual(
    filterPersonSummaries(rows, "running", "").map(({ person }) => person.id),
    ["gordon"]
  );
  assert.deepEqual(
    filterPersonSummaries(rows, "all", "ada grch38").map(({ person }) => person.id),
    ["ada"]
  );
  assert.deepEqual(
    filterLibraryFiles(gordon.files, "running", "realigned", context.jobs).map(({ id }) => id),
    ["f3"]
  );
});
