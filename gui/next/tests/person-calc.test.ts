import assert from "node:assert/strict";
import test from "node:test";
import type { Job } from "../src/jobs/api.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { ApiError, type Estimate } from "../src/tools/api.ts";
import {
  bestAdmixtureSource,
  bestLineageSource,
  calcLaunchKey,
  canCalculateCoverage,
  canCalculateMicroarrayStats,
  classifyCalcPreflight,
  classifyCalcStartError,
  derivePersonCalcState,
  findActiveCalcJob,
  nextCalcJobId,
  personCalcParams,
  reconcileCalcEntry,
  type PersonCalcLaunchEntry,
} from "../src/routes/library/person-calc.ts";

function makeFile(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: "file-1",
    name: "sample.cram",
    tag: "CRAM",
    size_gb: 12,
    status: "ready",
    path: "/data/ada/sample.cram",
    ...overrides,
  };
}

function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    id: "job-1",
    op: "qc/coverage",
    status: "running",
    created: "2026-12-13T10:00:00Z",
    inputs: { paths: ["/data/ada/sample.cram"] },
    ...overrides,
  };
}

test("personCalcParams builds exact default params for coverage, chip stats, lineage, and admixture", () => {
  assert.deepEqual(personCalcParams("qc/coverage", " /data/ada/sample.cram "), {
    input: "/data/ada/sample.cram",
  });
  assert.deepEqual(personCalcParams("microarray/identify", " /data/toni/23andme.zip "), {
    input: "/data/toni/23andme.zip",
    detailed: true,
  });
  for (const op of ["lineage/y", "lineage/mt", "ancestry/admixture"] as const) {
    assert.deepEqual(personCalcParams(op, "/data/ada/sample.cram"), {
      input: "/data/ada/sample.cram",
      download: false,
      network: "off",
    });
  }
});

test("personCalcParams requests detailed inspect for hFASTA while keeping cFASTA fast by default", () => {
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample_chrM.hfna.gz"), {
    input: "/data/ada/sample_chrM.hfna.gz",
    detailed: true,
  });
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample_chrY.hfna"), {
    input: "/data/ada/sample_chrY.hfna",
    detailed: true,
  });
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample.cfa.gz"), {
    input: "/data/ada/sample.cfa.gz",
    detailed: false,
  });
  assert.deepEqual(personCalcParams("inspect", "/data/ada/sample_chrM.fa.gz", { detailed: true }), {
    input: "/data/ada/sample_chrM.fa.gz",
    detailed: true,
  });
});

test("canCalculateMicroarrayStats enforces ready local RAW file in installed local sessions", () => {
  const readyRaw = makeFile({ id: "raw-1", name: "23andme.zip", tag: "RAW", path: "/data/toni/23andme.zip" });
  assert.equal(canCalculateMicroarrayStats(readyRaw, true, false), true);
  assert.equal(canCalculateMicroarrayStats(readyRaw, false, false), false);
  assert.equal(canCalculateMicroarrayStats(readyRaw, true, true), false);
  assert.equal(canCalculateMicroarrayStats(makeFile(), true, false), false);
  assert.equal(canCalculateMicroarrayStats({ ...readyRaw, status: "online_only" }, true, false), false);
  assert.equal(canCalculateMicroarrayStats({ ...readyRaw, status: "being_made" }, true, false), false);
  assert.equal(canCalculateMicroarrayStats({ ...readyRaw, path: "relative/23andme.zip" }, true, false), false);
  assert.equal(canCalculateMicroarrayStats({ ...readyRaw, path: undefined }, true, false), false);
});

test("canCalculateCoverage enforces ready local alignment in installed local sessions", () => {
  const ready = makeFile();
  assert.equal(canCalculateCoverage(ready, true, false), true);
  assert.equal(canCalculateCoverage(ready, false, false), false);
  assert.equal(canCalculateCoverage(ready, true, true), false);
  assert.equal(canCalculateCoverage(makeFile({ status: "online_only" }), true, false), false);
  assert.equal(canCalculateCoverage(makeFile({ status: "being_made" }), true, false), false);
  assert.equal(canCalculateCoverage(makeFile({ status: "needs_fix" }), true, false), false);
  assert.equal(canCalculateCoverage(makeFile({ readiness: { index: "missing" } }), true, false), false);
  assert.equal(canCalculateCoverage(makeFile({ path: "relative/sample.cram" }), true, false), false);
  assert.equal(canCalculateCoverage(makeFile({ path: undefined }), true, false), false);
});

test("bestLineageSource prefers primary alignment, then alignments, and respects mtDNA BCF exclusion", () => {
  const vcf = makeFile({ id: "vcf", name: "calls.vcf.gz", tag: "VCF", path: "/data/ada/calls.vcf.gz" });
  const bcf = makeFile({ id: "bcf", name: "calls.bcf", tag: "BCF", path: "/data/ada/calls.bcf" });
  const bam = makeFile({ id: "bam", name: "orig.bam", tag: "BAM", path: "/data/ada/orig.bam" });
  const cram = makeFile({ id: "cram", name: "realigned.cram", tag: "CRAM", path: "/data/ada/realigned.cram" });
  const kit = makeFile({ id: "kit", name: "chip.txt", tag: "RAW", path: "/data/ada/chip.txt" });
  const broken = makeFile({
    id: "broken",
    name: "broken.bam",
    tag: "BAM",
    path: "/data/ada/broken.bam",
    readiness: { index: "missing" },
  });

  assert.equal(bestLineageSource([kit, vcf, bam, cram], "y", cram)?.id, "cram");
  assert.equal(bestLineageSource([kit, vcf, bam], "y")?.id, "bam");
  assert.equal(bestLineageSource([broken, vcf], "y")?.id, "vcf");
  assert.equal(bestLineageSource([bcf], "y")?.id, "bcf");
  assert.equal(bestLineageSource([bcf], "mt"), undefined);
  assert.equal(bestLineageSource([bcf, vcf], "mt")?.id, "vcf");
  assert.equal(bestLineageSource([kit], "y")?.id, "kit");
  assert.equal(bestLineageSource([kit], "mt")?.id, "kit");
});

test("bestAdmixtureSource prefers preferred alignment, then genome files, then microarray files", () => {
  const kit = makeFile({ id: "kit", name: "chip.txt", tag: "RAW", path: "/data/ada/chip.txt" });
  const vcf = makeFile({ id: "vcf", name: "calls.vcf.gz", tag: "VCF", path: "/data/ada/calls.vcf.gz" });
  const bam = makeFile({ id: "bam", name: "orig.bam", tag: "BAM", path: "/data/ada/orig.bam" });
  const cram = makeFile({ id: "cram", name: "realigned.cram", tag: "CRAM", path: "/data/ada/realigned.cram" });

  assert.equal(bestAdmixtureSource([kit, vcf, bam, cram], cram)?.id, "cram");
  assert.equal(bestAdmixtureSource([kit, vcf, bam])?.id, "bam");
  assert.equal(bestAdmixtureSource([kit, vcf])?.id, "vcf");
  assert.equal(bestAdmixtureSource([kit])?.id, "kit");
  assert.equal(bestAdmixtureSource([]), undefined);
});

test("findActiveCalcJob scopes coverage by file path and lineage/admixture by person", () => {
  const fileA = makeFile({ id: "a", path: "/data/ada/a.cram" });
  const fileB = makeFile({ id: "b", path: "/data/ada/b.cram" });
  const person: Person = { id: "ada", name: "Ada", files: [fileA, fileB] };

  const covA = makeJob({ id: "cov-a", op: "qc/coverage", inputs: { paths: ["/data/ada/a.cram"] } });
  const covQuickA = makeJob({
    id: "cov-quick-a",
    op: "qc/coverage",
    recipe_selector: "quick",
    inputs: { paths: ["/data/ada/a.cram"] },
  });
  const covDone = makeJob({
    id: "cov-done",
    op: "qc/coverage",
    status: "succeeded",
    inputs: { paths: ["/data/ada/b.cram"] },
  });
  const mixB = makeJob({
    id: "mix-b",
    op: "ancestry/admixture",
    status: "queued",
    inputs: { paths: ["/data/ada/b.cram"] },
  });
  const tracked = makeJob({ id: "tracked-y", op: "lineage/y", status: "running", inputs: undefined });

  assert.equal(findActiveCalcJob([covQuickA], "qc/coverage", { filePath: "/data/ada/a.cram" }), undefined);
  assert.equal(
    findActiveCalcJob([covQuickA, covA, covDone], "qc/coverage", { filePath: "/data/ada/a.cram" })?.id,
    "cov-a"
  );
  assert.equal(findActiveCalcJob([covA, covDone], "qc/coverage", { filePath: "/data/ada/b.cram" }), undefined);
  assert.equal(findActiveCalcJob([mixB], "ancestry/admixture", { filePath: "/data/ada/a.cram", person })?.id, "mix-b");
  assert.equal(
    findActiveCalcJob([tracked], "lineage/y", { filePath: "/data/ada/a.cram", person, trackedJobId: "tracked-y" })?.id,
    "tracked-y"
  );

  const chipA = makeJob({ id: "chip-a", op: "microarray/identify", inputs: { paths: ["/data/toni/23andme.zip"] } });
  const toni: Person = {
    id: "toni",
    name: "Toni Li",
    files: [
      makeFile({ id: "r1", tag: "RAW", path: "/data/toni/23andme.zip" }),
      makeFile({ id: "r2", tag: "RAW", path: "/data/toni/myheritage.zip" }),
    ],
  };
  assert.equal(
    findActiveCalcJob([chipA], "microarray/identify", { filePath: "/data/toni/23andme.zip", person: toni })?.id,
    "chip-a"
  );
  assert.equal(
    findActiveCalcJob([chipA], "microarray/identify", { filePath: "/data/toni/myheritage.zip", person: toni }),
    undefined
  );
});

test("classifyCalcPreflight and classifyCalcStartError flag missing reference data and uncertain errors", () => {
  const missingPlan: Estimate = {
    ready: false,
    diagnostics: [
      {
        code: "analysis_data_missing",
        severity: "error",
        message: "Missing local analysis data: HGDP+1KG ancestry reference.",
        download: { kind: "analysis", id: "ancestry/admixture", label: "HGDP+1KG ancestry reference" },
      },
    ],
    steps: [],
    output_bytes: null,
    temp_bytes: null,
    memory_bytes: null,
    download_bytes: null,
    uncertainty: [],
  };
  const preflightErr = classifyCalcPreflight(missingPlan, "blocked");
  assert.equal(preflightErr.needsReferenceData, true);
  assert.equal(preflightErr.diagnostic?.code, "analysis_data_missing");

  const rejected = classifyCalcStartError(new ApiError(400, "usage", "Bad input"), "failed", "uncertain");
  assert.equal(rejected.uncertain, undefined);
  assert.equal(rejected.needsReferenceData, false);
  assert.equal(rejected.diagnostic?.code, "usage");

  const blockedOffline = classifyCalcStartError(
    new ApiError(403, "download_network_blocked", "Offline"),
    "failed",
    "uncertain"
  );
  assert.equal(blockedOffline.needsReferenceData, true);

  const serverErr = classifyCalcStartError(new ApiError(503, "busy", "Busy"), "failed", "uncertain");
  assert.equal(serverErr.uncertain, true);
  assert.equal(serverErr.fallback, "uncertain");

  const duplicateId = classifyCalcStartError(new ApiError(409, "job_id_in_use", "Duplicate"), "failed", "uncertain");
  assert.equal(duplicateId.uncertain, true);
});

test("uncertain start retains submitted jobId in locked state and reconciles that exact attempt", () => {
  const file = makeFile({ id: "f1", path: "/data/ada/sample.cram" });
  const person: Person = { id: "ada", name: "Ada", files: [file] };
  const uncertainError = classifyCalcStartError(new Error("timeout"), "failed", "check jobs");
  const uncertainEntry: PersonCalcLaunchEntry = {
    state: "uncertain",
    op: "qc/coverage",
    jobId: "attempt-uuid-1",
    error: uncertainError,
  };

  // 1. Before refresh finds the job, the runner stays locked (busy=true) and displays the uncertain notice.
  const lockedState = derivePersonCalcState(uncertainEntry, "qc/coverage", [], {
    filePath: file.path,
    person,
  });
  assert.equal(lockedState.busy, true);
  assert.equal(lockedState.jobId, undefined);
  assert.equal(lockedState.error?.uncertain, true);

  // 2. While disconnected (refresh failed), the uncertain lock MUST stay intact.
  const stillLocked = reconcileCalcEntry(uncertainEntry, new Map(), {
    refreshed: true,
    disconnected: true,
    startFailedFallback: "failed",
  });
  assert.deepEqual(stillLocked.next, uncertainEntry);

  // 3. When refresh discovers the exact submitted jobId running, promote to submitted without unlocking/duplicating.
  const acceptedJob = makeJob({ id: "attempt-uuid-1", status: "running", inputs: undefined });
  const promoted = reconcileCalcEntry(uncertainEntry, new Map([[acceptedJob.id, acceptedJob]]), {
    refreshed: true,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.deepEqual(promoted.next, {
    state: "submitted",
    op: "qc/coverage",
    jobId: "attempt-uuid-1",
    seenInStore: true,
  });
  assert.equal(promoted.submittedId, "attempt-uuid-1");

  // 4. After a connected empty refresh, retry is offered while PRESERVING retryJobId
  //    (absence during daemon admission does not guarantee refusal).
  const unlocked = reconcileCalcEntry(uncertainEntry, new Map(), {
    refreshed: true,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.deepEqual(unlocked.next, {
    state: "error",
    op: "qc/coverage",
    error: uncertainError,
    retryJobId: "attempt-uuid-1",
  });
  const retryState = derivePersonCalcState(unlocked.next, "qc/coverage", [], {
    filePath: file.path,
    person,
  });
  assert.equal(retryState.busy, false);
  assert.equal(retryState.error?.uncertain, true);
});

test("empty connected refresh retains uncertain attempt ID for retry and late visibility", () => {
  const file = makeFile({ id: "f1", path: "/data/ada/sample.cram" });
  const person: Person = { id: "ada", name: "Ada", files: [file] };
  const uncertainError = classifyCalcStartError(new Error("timeout"), "failed", "check jobs");
  const uncertainEntry: PersonCalcLaunchEntry = {
    state: "uncertain",
    op: "qc/coverage",
    jobId: "attempt-uuid-42",
    error: uncertainError,
  };

  // 1. Connected empty refresh (e.g. daemon reserved ID before publishing in m.jobs).
  const afterEmpty = reconcileCalcEntry(uncertainEntry, new Map(), {
    refreshed: true,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.deepEqual(afterEmpty.next, {
    state: "error",
    op: "qc/coverage",
    error: uncertainError,
    retryJobId: "attempt-uuid-42",
  });
  const afterEmptyEntry = afterEmpty.next;
  assert.ok(afterEmptyEntry);

  // 2. Retrying MUST resend the exact same attempt ID (never allocating a fresh UUID).
  let allocated = 0;
  const retryId = nextCalcJobId(afterEmptyEntry, () => {
    allocated += 1;
    return "fresh-uuid-should-not-be-used";
  });
  assert.equal(retryId, "attempt-uuid-42");
  assert.equal(allocated, 0);

  // 3. Subsequent empty refreshes keep retryJobId intact.
  const stillPreserved = reconcileCalcEntry(afterEmptyEntry, new Map(), {
    refreshed: true,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.deepEqual(stillPreserved.next, afterEmptyEntry);

  // 4. Late visibility of the original job (active) promotes back to submitted without duplicating.
  const lateRunning = makeJob({ id: "attempt-uuid-42", status: "running", inputs: undefined });
  const derivedLate = derivePersonCalcState(afterEmptyEntry, "qc/coverage", [lateRunning], {
    filePath: file.path,
    person,
  });
  assert.equal(derivedLate.busy, true);
  assert.equal(derivedLate.jobId, "attempt-uuid-42");

  const latePromoted = reconcileCalcEntry(afterEmptyEntry, new Map([[lateRunning.id, lateRunning]]), {
    refreshed: false,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.deepEqual(latePromoted.next, {
    state: "submitted",
    op: "qc/coverage",
    jobId: "attempt-uuid-42",
    seenInStore: true,
  });
  assert.equal(latePromoted.submittedId, "attempt-uuid-42");

  // 5. Late visibility of a succeeded original job fires succeededId and clears the entry.
  const lateSucceeded = makeJob({ id: "attempt-uuid-42", status: "succeeded", inputs: undefined });
  const lateDone = reconcileCalcEntry(afterEmptyEntry, new Map([[lateSucceeded.id, lateSucceeded]]), {
    refreshed: false,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.equal(lateDone.next, undefined);
  assert.equal(lateDone.succeededId, "attempt-uuid-42");

  // 6. Late visibility of a failed original job clears retryJobId so a new retry allocates fresh.
  const lateFailed = makeJob({
    id: "attempt-uuid-42",
    status: "failed",
    error: { code: "tool_failed", message: "boom" },
    inputs: undefined,
  });
  const lateErrored = reconcileCalcEntry(afterEmptyEntry, new Map([[lateFailed.id, lateFailed]]), {
    refreshed: false,
    disconnected: false,
    startFailedFallback: "failed",
  });
  assert.equal(lateErrored.next?.state, "error");
  assert.equal(lateErrored.next?.state === "error" ? lateErrored.next.retryJobId : undefined, undefined);
  assert.equal(
    nextCalcJobId(lateErrored.next, () => "fresh-uuid-after-terminal-failure"),
    "fresh-uuid-after-terminal-failure"
  );
});

test("calcLaunchKey shares per-file ops across routes by canonical path while scoping person ops by scopeKey", () => {
  assert.equal(
    calcLaunchKey("microarray/identify", "toni:file-1", "/data/toni/23andme_v5.zip"),
    calcLaunchKey("microarray/identify", "unassigned:file-1", "/data/toni/23andme_v5.zip")
  );
  assert.equal(
    calcLaunchKey("qc/coverage", "person-a:f1", "/data/ada/sample.cram"),
    calcLaunchKey("qc/coverage", "person-b:f2", "/data/ada/sample.cram")
  );
  assert.notEqual(
    calcLaunchKey("lineage/y", "person-a", "/data/ada/sample.cram"),
    calcLaunchKey("lineage/y", "person-b", "/data/ada/sample.cram")
  );
});
