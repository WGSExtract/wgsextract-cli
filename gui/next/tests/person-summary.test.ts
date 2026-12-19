import assert from "node:assert/strict";
import test from "node:test";
import type { Job } from "../src/jobs/api.ts";
import { activeWork } from "../src/jobs/rail.ts";
import { readProgress, type GenomeFile, type Person } from "../src/library.ts";
import {
  buildName,
  buildReference,
  fileIssue,
  fileKind,
  fileUnverified,
  isGeneratedFile,
  isGeneratedSubfolder,
  isHfasta,
  referenceIssue,
} from "../src/routes/library/model.ts";
import { onlineOnlyInputs } from "../src/tools/offline-preflight.ts";
import {
  fileIsRunning,
  filterLibraryFileGroups,
  filterLibraryFiles,
  filterPersonSummaries,
  summarizeBuilds,
  summarizeCoverage,
  summarizeFileTypes,
  summarizePerson,
} from "../src/routes/library/person-summary.ts";
import { repairPlan } from "../src/routes/library/repair-plan.ts";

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
  for (const alias of ["hg18", "NCBI36", "NCBI 36", "Build 36", "build 36", "build_36", "b36"]) {
    assert.equal(buildName(alias), "NCBI36", `buildName(${alias})`);
  }
  assert.equal(
    buildReference(makeFile({ id: "b36", name: "legacy.bam", tag: "BAM", build: "Build 36", ref: "hg18" })),
    "NCBI36 · hg18"
  );
  assert.deepEqual(summarizeBuilds([makeFile({ id: "b36", name: "legacy.bam", tag: "BAM", build: "Build 36" })]), [
    "NCBI36",
  ]);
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
  assert.equal(summarizeCoverage([makeFile({ id: "zero-bam", name: "empty.bam", tag: "BAM", depth: 0 })]), "0×");
  assert.equal(
    summarizeCoverage([
      makeFile({ id: "zero-cram", name: "empty.cram", tag: "CRAM", depth: 0, depth_estimated: true }),
    ]),
    "≈ 0×"
  );
  assert.equal(summarizeCoverage([makeFile({ id: "v", name: "calls.vcf", tag: "VCF", depth: 0 })]), undefined);
});

test("summarizePerson tracks running progress, attention badges, quick fixes and filtering", () => {
  const runningJob = makeJob({ id: "j-run", op: "reads/realign", status: "running" });
  const failedJob = makeJob({ id: "j-fail", op: "call/small", status: "failed" });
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
  const [adaRow, gordonRow, alexRow] = rows;
  assert.ok(adaRow && gordonRow && alexRow);
  assert.equal(adaRow.statusTone, "needs_fix");
  assert.equal(adaRow.statusLabel, "1 file needs a fix");
  assert.equal(adaRow.quickFixCount, 1);
  assert.equal(adaRow.needsAttention, true);

  assert.equal(gordonRow.running, true);
  assert.equal(gordonRow.statusTone, "being_made");
  assert.equal(gordonRow.work?.progress?.fraction, 0.42);

  assert.equal(alexRow.failedJob, true);
  assert.equal(alexRow.needsAttention, true);
  assert.equal(alexRow.statusTone, "failed");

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

test("SSE progress replaces the job snapshot atomically without mixing scope or stale ETA", () => {
  const runningJob = makeJob({
    id: "j-realign",
    op: "reads/realign",
    status: "running",
    progress: { stage: "align", fraction: 0.5, fraction_scope: "job", eta_s: 600 },
  });
  const gordon: Person = {
    id: "gordon",
    name: "Gordon",
    files: [makeFile({ id: "f1", name: "gordon.bam", tag: "BAM", path: "/fixture/gordon.bam" })],
  };
  const stepUpdate = readProgress(JSON.stringify({ stage: "sort", fraction: 0.9, fraction_scope: "step" }));
  const summary = summarizePerson(gordon, {
    jobs: new Map([[runningJob.id, runningJob]]),
    liveWork: new Map([["gordon", runningJob]]),
    jobProgress: (job) => job.progress,
    progress: { "j-realign": stepUpdate },
  });
  assert.deepEqual(summary.work?.progress, { stage: "sort", fraction: 0.9, fraction_scope: "step" });
  assert.equal(summary.work?.progress?.eta_s, undefined);

  // Empty disconnect sentinel falls back to the job store snapshot cleanly.
  const afterDisconnect = summarizePerson(gordon, {
    jobs: new Map([[runningJob.id, runningJob]]),
    liveWork: new Map([["gordon", runningJob]]),
    jobProgress: (job) => job.progress,
    progress: { "j-realign": {} },
  });
  assert.deepEqual(afterDisconnect.work?.progress, {
    stage: "align",
    fraction: 0.5,
    fraction_scope: "job",
    eta_s: 600,
  });
});

test("a person with both a running job and an unresolved failed job keeps attention and respects dismissal/retry", () => {
  const gordon: Person = {
    id: "gordon",
    name: "Gordon",
    files: [
      makeFile({
        id: "f1",
        name: "gordon.bam",
        tag: "BAM",
        path: "/fixture/gordon.bam",
        readiness: { coordinate_sorted: true },
      }),
    ],
  };
  const runningJob = makeJob({
    id: "j-run",
    op: "qc/coverage",
    status: "running",
    created: "2026-01-01T02:00:00Z",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });
  const failedJob = makeJob({
    id: "j-fail",
    op: "call/small",
    status: "failed",
    created: "2026-01-01T01:00:00Z",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });

  const allJobs = [runningJob, failedJob];
  const rail = activeWork(allJobs, [gordon], gordon.files);
  const summary = summarizePerson(gordon, {
    jobs: new Map(allJobs.map((job) => [job.id, job])),
    liveWork: rail.activeByPerson,
    attentionWork: rail.attentionByPerson,
    activePaths: rail.activePaths,
    jobProgress: (job) => job.progress,
    progress: {},
  });
  assert.equal(summary.running, true);
  assert.equal(summary.work?.id, "j-run");
  assert.equal(summary.failedJob, true);
  assert.equal(summary.attentionJob?.id, "j-fail");
  assert.equal(summary.needsAttention, true);
  assert.deepEqual(
    filterPersonSummaries([summary], "attention", "").map(({ person }) => person.id),
    ["gordon"]
  );
  assert.deepEqual(
    filterPersonSummaries([summary], "running", "").map(({ person }) => person.id),
    ["gordon"]
  );

  // Dismissing the failed job clears attention while keeping running progress.
  const dismissedRail = activeWork(allJobs, [gordon], gordon.files, new Set(["j-fail"]));
  const afterDismiss = summarizePerson(gordon, {
    jobs: new Map(allJobs.map((job) => [job.id, job])),
    liveWork: dismissedRail.activeByPerson,
    attentionWork: dismissedRail.attentionByPerson,
    activePaths: dismissedRail.activePaths,
    jobProgress: (job) => job.progress,
    progress: {},
  });
  assert.equal(afterDismiss.running, true);
  assert.equal(afterDismiss.failedJob, false);
  assert.equal(afterDismiss.attentionJob, undefined);
  assert.equal(afterDismiss.needsAttention, false);

  // Retrying the failed job also clears attention.
  const retryJob = makeJob({
    id: "j-retry",
    op: "call/small",
    status: "queued",
    created: "2026-01-01T03:00:00Z",
    rerun_of: "j-fail",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });
  const retriedJobs = [...allJobs, retryJob];
  const retriedRail = activeWork(retriedJobs, [gordon], gordon.files);
  const afterRetry = summarizePerson(gordon, {
    jobs: new Map(retriedJobs.map((job) => [job.id, job])),
    liveWork: retriedRail.activeByPerson,
    attentionWork: retriedRail.attentionByPerson,
    activePaths: retriedRail.activePaths,
    jobProgress: (job) => job.progress,
    progress: {},
  });
  assert.equal(afterRetry.running, true);
  assert.equal(afterRetry.failedJob, false);
  assert.equal(afterRetry.attentionJob, undefined);
  assert.equal(afterRetry.needsAttention, false);
});

test("fileIsRunning and filterLibraryFiles match active jobs on ready and unassigned inputs by path", () => {
  const coverageJob = makeJob({
    id: "j-cov",
    op: "qc/coverage",
    status: "running",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });
  const indexUnassignedJob = makeJob({
    id: "j-idx",
    op: "reads/index",
    status: "queued",
    inputs: { paths: ["C:\\Data\\incoming.bam"] },
  });
  const finishedJob = makeJob({
    id: "j-done",
    op: "qc/coverage",
    status: "succeeded",
    inputs: { paths: ["/fixture/idle.cram"] },
  });
  const probeJob = makeJob({
    id: "j-probe",
    op: "tools/list",
    status: "running",
    inputs: { paths: ["/fixture/idle.cram"] },
  });
  const jobs = new Map([coverageJob, indexUnassignedJob, finishedJob, probeJob].map((job) => [job.id, job]));

  const gordonBam = makeFile({ id: "f-bam", name: "gordon.bam", tag: "BAM", path: "/fixture/gordon.bam" });
  const idleCram = makeFile({ id: "f-idle", name: "idle.cram", tag: "CRAM", path: "/fixture/idle.cram" });
  const unassignedBam = makeFile({
    id: "u-bam",
    name: "incoming.bam",
    tag: "BAM",
    location: "c:/data/incoming.bam",
  });

  assert.equal(fileIsRunning(gordonBam, jobs), true);
  assert.equal(fileIsRunning(idleCram, jobs), false);
  assert.equal(fileIsRunning(unassignedBam, jobs), true);
  assert.deepEqual(
    filterLibraryFiles([gordonBam, idleCram], "running", "", jobs).map(({ id }) => id),
    ["f-bam"]
  );
  assert.deepEqual(
    filterLibraryFiles([unassignedBam, idleCram], "running", "", jobs, "Not assigned").map(({ id }) => id),
    ["u-bam"]
  );
});

test("filterLibraryFileGroups keeps attention and running job groups eligible in All files while applying search", () => {
  const alex: Person = {
    id: "alex",
    name: "Alex Moreno",
    files: [
      makeFile({
        id: "alex-bam",
        name: "alex.bam",
        tag: "BAM",
        build: "GRCh38",
        path: "/fixture/alex.bam",
        readiness: { coordinate_sorted: true },
      }),
      makeFile({
        id: "alex-vcf",
        name: "alex_idle.vcf.gz",
        tag: "VCF",
        build: "GRCh37",
        path: "/fixture/alex_idle.vcf.gz",
      }),
    ],
  };
  const ada: Person = {
    id: "ada",
    name: "Ada Lovelace",
    files: [
      makeFile({
        id: "ada-bam",
        name: "ada.bam",
        tag: "BAM",
        build: "GRCh38",
        path: "/fixture/ada.bam",
        readiness: { coordinate_sorted: true },
      }),
    ],
  };
  const sam: Person = {
    id: "sam",
    name: "Sam Chen",
    files: [
      makeFile({
        id: "sam-bam",
        name: "sam.bam",
        tag: "BAM",
        build: "GRCh38",
        path: "/fixture/sam.bam",
        readiness: { coordinate_sorted: true },
      }),
    ],
  };

  const failedJob = makeJob({
    id: "j-alex-fail",
    op: "call/small",
    status: "failed",
    inputs: { paths: ["/fixture/alex.bam"] },
  });
  const runningByPath = makeJob({
    id: "j-ada-cov",
    op: "qc/coverage",
    status: "running",
    inputs: { paths: ["/fixture/ada.bam"] },
  });
  const runningByPerson = makeJob({
    id: "j-sam-person",
    op: "reads/align",
    status: "queued",
  });

  const allJobs = [failedJob, runningByPath, runningByPerson];
  const jobs = new Map(allJobs.map((job) => [job.id, job]));
  const people = [alex, ada, sam];
  const inventory = people.flatMap((person) => person.files);
  const rail = activeWork(allJobs, people, inventory);

  const summarize = (dismissed?: ReadonlySet<string>) => {
    const activeRail = dismissed ? activeWork(allJobs, people, inventory, dismissed) : rail;
    const personWork = new Map(activeRail.activeByPerson);
    personWork.set("sam", runningByPerson);
    return people.map((person) =>
      summarizePerson(person, {
        jobs,
        liveWork: personWork,
        attentionWork: activeRail.attentionByPerson,
        activePaths: activeRail.activePaths,
        jobProgress: (job) => job.progress,
        progress: {},
      })
    );
  };

  const summaries = summarize();

  // Needs attention keeps Alex (ready files, unresolved failed job) and exposes the attentionJob.
  const attentionAll = filterLibraryFileGroups(summaries, "attention", "", jobs, rail.activePaths);
  assert.deepEqual(
    attentionAll.map(({ summary, files }) => ({
      id: summary.person.id,
      job: summary.attentionJob?.id,
      files: files.map(({ id }) => id),
    })),
    [{ id: "alex", job: "j-alex-fail", files: [] }]
  );

  // Search query still filters attention groups by person, input file, or job op, and rejects mismatches.
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "attention", "alex", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    ["alex"]
  );
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "attention", "variant calling", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    ["alex"]
  );
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "attention", "ada", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    []
  );
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "attention", "alex_idle", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    []
  );

  // Dismissing the failed job removes Alex from Needs attention in All files.
  assert.deepEqual(
    filterLibraryFileGroups(summarize(new Set(["j-alex-fail"])), "attention", "", jobs, rail.activePaths),
    []
  );

  // Running keeps both Ada (active by input path, with her running file row) and Sam (active by person, with no file match).
  const runningAll = filterLibraryFileGroups(summaries, "running", "", jobs, rail.activePaths);
  assert.deepEqual(
    runningAll.map(({ summary, files }) => ({
      id: summary.person.id,
      job: summary.work?.id,
      files: files.map(({ id }) => id),
    })),
    [
      { id: "ada", job: "j-ada-cov", files: ["ada-bam"] },
      { id: "sam", job: "j-sam-person", files: [] },
    ]
  );

  // Running search matches person-scoped active jobs and excludes non-matching people.
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "running", "sam", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    ["sam"]
  );
  assert.deepEqual(
    filterLibraryFileGroups(summaries, "running", "alex", jobs, rail.activePaths).map(
      ({ summary }) => summary.person.id
    ),
    []
  );
});

test("online-only files summarize as neutral Online only without triggering unverified checks", () => {
  const cloudBam = makeFile({
    id: "cloud-bam",
    name: "cloud.bam",
    tag: "BAM",
    status: "online_only",
    depth: 30,
  });
  const localVcf = makeFile({
    id: "local-vcf",
    name: "local.vcf.gz",
    tag: "VCF",
    status: "ready",
  });
  assert.equal(fileUnverified(cloudBam), false);
  assert.equal(summarizeCoverage([cloudBam]), undefined);

  const person: Person = { id: "p-cloud", name: "Cloud Person", files: [cloudBam] };
  const summary = summarizePerson(person, {
    jobs: new Map(),
    liveWork: new Map(),
    jobProgress: () => undefined,
    progress: {},
  });
  assert.equal(summary.statusTone, "neutral");
  assert.equal(summary.statusLabel, "Online only");
  assert.equal(summary.needsAttention, false);
  assert.equal(summary.searchText.includes("online only"), true);

  const cloudUnknown = makeFile({
    id: "cloud-txt",
    name: "23andme.txt",
    tag: "unknown",
    status: "online_only",
    location: "/cloud/23andme.txt",
  });
  assert.equal(summarizeFileTypes([cloudBam, cloudUnknown]), "1 BAM · 1 Unknown");

  assert.deepEqual(
    onlineOnlyInputs({
      values: { input: "/cloud/cloud.bam" },
      library: { people: [person], unassigned: [localVcf], unlisted: [] },
      multi: [{ path: "/cloud/cloud.bam", name: "cloud.bam", file: cloudBam }],
    }).map(({ id }) => id),
    ["cloud-bam"]
  );
});

test("generated subfolder files and missing references are not flagged as fix errors", () => {
  const generatedSubfolder = makeFile({
    id: "sub-bam",
    name: "unmapped.bam",
    tag: "BAM",
    folder: "WGSEv6",
    status: "needs_fix",
    readiness: { coordinate_sorted: false, index: "missing" },
  });
  assert.equal(isGeneratedSubfolder(generatedSubfolder), true);
  assert.equal(fileIssue(generatedSubfolder), undefined);
  assert.equal(fileUnverified(generatedSubfolder), false);

  const missingRefTopLevel = makeFile({
    id: "top-cram",
    name: "lab_original.cram",
    tag: "CRAM",
    build: "GRCh38",
    ref: "hg38",
    readiness: {
      coordinate_sorted: true,
      index: "present",
      catalog_reference: "missing",
    },
  });
  assert.equal(isGeneratedSubfolder(missingRefTopLevel), false);
  assert.equal(fileIssue(missingRefTopLevel), undefined);
  assert.ok(referenceIssue(missingRefTopLevel));

  const plan = repairPlan(
    [{ id: "p1", name: "Tester", files: [generatedSubfolder, missingRefTopLevel] }],
    [],
    () => undefined
  );
  assert.equal(plan.items.length, 0);
});

test("explicit origin governs validation and stale indexes or uncompressed lab FASTQs are flagged", () => {
  const generatedTopLevel = makeFile({
    id: "gen-top",
    name: "sample_1%_unsorted.bam",
    tag: "BAM",
    origin: "generated",
    status: "needs_fix",
    readiness: { coordinate_sorted: false, index: "missing" },
  });
  assert.equal(isGeneratedFile(generatedTopLevel), true);
  assert.equal(fileIssue(generatedTopLevel), undefined);

  const staleIndexOriginal = makeFile({
    id: "lab-stale",
    name: "lab.bam",
    tag: "BAM",
    origin: "lab",
    location: "/lab/lab.bam",
    readiness: { coordinate_sorted: true, index: "stale" },
  });
  assert.equal(isGeneratedFile(staleIndexOriginal), false);
  assert.equal(fileIssue(staleIndexOriginal), "Index is older than file");
  const stalePlan = repairPlan([{ id: "p1", name: "Tester", files: [staleIndexOriginal] }], [], () => undefined);
  assert.equal(stalePlan.items.length, 1);
  const [staleItem] = stalePlan.items;
  assert.ok(staleItem);
  assert.equal(staleItem.eligibility.kind, "eligible");
  if (staleItem.eligibility.kind === "eligible") {
    assert.equal(staleItem.eligibility.op, "reads/index");
  }

  const plainFastqOriginal = makeFile({
    id: "lab-fq",
    name: "reads_R1.fastq",
    tag: "FASTQ",
    origin: "lab",
    status: "needs_fix",
    readiness: { fastq_uncompressed: true },
  });
  assert.equal(fileIssue(plainFastqOriginal), "FASTQ is not gzipped");
});

test("#2779: hFASTA files are recognized in file summaries, builds, and kind helpers", () => {
  const mt = makeFile({ id: "mt-1", name: "ada_chrM.hfna.gz", tag: "hFASTA", build: "hg38" });
  const y = makeFile({ id: "y-1", name: "ada_chrY.hfna.gz", tag: "HFNA", build: "t2t" });
  const df = makeFile({ id: "df-1", name: "ada.dfna.gz", tag: "dFASTA", build: "hg38" });

  assert.equal(isHfasta(mt), true);
  assert.equal(isHfasta(y), true);
  assert.equal(isHfasta(df), false);
  assert.equal(fileKind("hFASTA"), "hFASTA");
  assert.equal(fileKind("HFNA"), "hFASTA");
  assert.equal(summarizeFileTypes([mt, y, df]), "1 dFASTA · 2 hFASTA");
  assert.deepEqual(summarizeBuilds([mt, y]), ["GRCh38", "T2T CHM13"]);
});
