import assert from "node:assert/strict";
import test from "node:test";
import type { Job } from "../src/jobs/api.ts";
import { activeWork, screenProgressVisibility, sidebarLiveWork, sidebarRunningJob } from "../src/jobs/rail.ts";
import type { GenomeFile, Person } from "../src/library.ts";

function makeFile(overrides: Partial<GenomeFile> & { id: string; name: string }): GenomeFile {
  return {
    tag: "BAM",
    size_gb: 2,
    status: "ready",
    ...overrides,
  };
}

function makeJob(overrides: Partial<Job> & { id: string; op: string }): Job {
  return {
    status: "running",
    created: "2026-12-06T09:00:00Z",
    ...overrides,
  };
}

const gordonOrig = makeFile({
  id: "f-orig",
  name: "gordon.bam",
  path: "/fixture/gordon.bam",
  active_job: "j-realign",
});
const gordonMaking = makeFile({
  id: "f-making",
  name: "gordon_grch38.cram",
  tag: "CRAM",
  path: "/fixture/gordon_grch38.cram",
  status: "being_made",
  job: "j-realign",
});
const adaFile = makeFile({ id: "f-ada", name: "ada.cram", tag: "CRAM", path: "/fixture/ada.cram" });
const unassignedMaking = makeFile({
  id: "f-unassigned",
  name: "incoming.cram",
  tag: "CRAM",
  path: "/fixture/incoming.cram",
  status: "being_made",
  job: "j-unassigned",
});

const gordon: Person = { id: "p-gordon", name: "Gordon", files: [gordonOrig, gordonMaking] };
const ada: Person = { id: "p-ada", name: "Ada", files: [adaFile] };
const people: Person[] = [gordon, ada];
const inventory: GenomeFile[] = [gordonOrig, gordonMaking, adaFile, unassignedMaking];

test("#2785: activeWork derives attention without reading finished-history timestamps", () => {
  let finishedReads = 0;
  const retained: Job[] = Array.from({ length: 64 }, (_, index) => ({
    id: `retained-${index}`,
    op: "reads/index",
    status: "succeeded",
    created: "2026-12-06T08:00:00Z",
    get finished() {
      finishedReads += 1;
      return new Date(Date.UTC(2026, 11, 6, 8, 64 - index)).toISOString();
    },
  }));
  const failed = (id: string, overrides: Partial<Job> = {}) =>
    makeJob({
      id,
      op: "reads/index",
      status: "failed",
      created: "2026-12-06T09:00:00Z",
      inputs: { paths: ["/fixture/gordon.bam"] },
      ...overrides,
    });
  const tiedFirst = failed("tied-first");
  const tiedLast = failed("tied-last", { status: "interrupted" });
  const matchingSuccess = makeJob({
    id: "matching-success",
    op: "reads/index",
    status: "succeeded",
    created: "2026-12-06T10:00:00Z",
    analysis_key: "matching-input",
  });
  const running = makeJob({
    id: "running",
    op: "reads/index",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });
  const retry = makeJob({ id: "retry", op: "reads/index", status: "queued", rerun_of: "retried" });
  const sameTimeFailure = failed("same-time-failure", {
    created: matchingSuccess.created,
    analysis_key: matchingSuccess.analysis_key,
    inputs: { paths: ["/fixture/ada.cram"] },
  });
  const jobs = [
    ...retained,
    tiedFirst,
    tiedLast,
    failed("dismissed"),
    failed("resolved", { analysis_key: matchingSuccess.analysis_key }),
    matchingSuccess,
    sameTimeFailure,
    failed("retried"),
    retry,
    running,
    failed("background", { origin: { surface: "automatic" } }),
  ];
  const originalIds = jobs.map(({ id }) => id);
  const rail = activeWork(jobs, people, inventory, new Set(["dismissed"]));

  assert.equal(finishedReads, 0, "sidebar attention must not derive finished-history order");
  assert.equal(rail.count, 2);
  assert.equal(rail.attention, 3);
  assert.equal(rail.attentionByPerson.get(gordon.id), tiedLast);
  assert.equal(rail.attentionByPerson.get(ada.id), sameTimeFailure);
  assert.equal(rail.activeByPerson.get(gordon.id), running);
  assert.equal(rail.byPerson.get(gordon.id), running);
  assert.equal(rail.byPerson.get(ada.id), sameTimeFailure);
  assert.equal(rail.running?.job, running);
  assert.deepEqual(
    rail.runningJobs.map(({ job }) => job.id),
    [running.id]
  );
  assert.deepEqual([...rail.activePaths], ["/fixture/gordon.bam"]);
  assert.deepEqual(
    jobs.map(({ id }) => id),
    originalIds
  );
});

test("#2286: Library hides only claimed progress views and batch progress while keeping unrendered jobs in the sidebar", () => {
  const realign = makeJob({
    id: "j-realign",
    op: "reads/realign",
    inputs: { paths: ["/fixture/gordon.bam"] },
    progress: { fraction: 0.64, fraction_scope: "job" },
  });
  const refDownload = makeJob({
    id: "j-ref",
    op: "ref/get",
    lane: "download",
    progress: { fraction: 0.45, fraction_scope: "job" },
  });
  const unassignedJob = makeJob({ id: "j-unassigned", op: "reads/convert" });

  const jobs = new Map<string, Job>([
    [realign.id, realign],
    [unassignedJob.id, unassignedJob],
    [refDownload.id, refDownload],
  ]);
  const rail = activeWork(jobs.values(), people, inventory);

  // Without mounted claims (e.g. Gordon's row filtered out by search), Library does not suppress Gordon's sidebar card.
  const unrendered = screenProgressVisibility({
    screen: "library",
    loadState: "ready",
    people,
    unassigned: [unassignedMaking],
    rail,
  });
  assert.equal(unrendered.hidesBatchProgress, true);
  assert.equal(unrendered.jobIds.size, 0);
  assert.equal(sidebarRunningJob(rail, unrendered.jobIds)?.job.id, "j-realign");

  // With only Gordon's row claimed (People summary), an unrendered pending file job still falls back to the sidebar.
  const peopleOnly = screenProgressVisibility({
    screen: "library",
    loadState: "ready",
    people,
    unassigned: [unassignedMaking],
    rail,
    claimedIds: new Set(["j-realign"]),
  });
  assert.equal(peopleOnly.jobIds.has("j-realign"), true);
  assert.equal(peopleOnly.jobIds.has("j-unassigned"), false);
  assert.equal(sidebarRunningJob(rail, peopleOnly.jobIds)?.job.id, "j-unassigned");

  // When both Library renderers are claimed, the sidebar falls back to the off-library reference download.
  const allLibraryClaimed = screenProgressVisibility({
    screen: "library",
    loadState: "ready",
    people,
    unassigned: [unassignedMaking],
    rail,
    claimedIds: new Set(["j-realign", "j-unassigned"]),
  });
  assert.equal(sidebarRunningJob(rail, allLibraryClaimed.jobIds)?.job.id, "j-ref");

  // When a library batch is active on the Library page, the sidebar hides the duplicate batch bar.
  const batch = { label: "Indexing 1 of 2", complete: 0, total: 2 };
  const onLibrary = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "library" },
    "ready",
    people,
    [unassignedMaking],
    batch
  );
  assert.deepEqual(onLibrary, {});

  // Off the Library page, the sidebar shows the batch bar again.
  const onSettings = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "other" },
    "ready",
    people,
    [unassignedMaking],
    batch
  );
  assert.deepEqual(onSettings, { batchProgress: batch });
});

test("#2286: Person page hides its realign banner job and claimed file-row jobs without hiding other people's jobs", () => {
  const realign = makeJob({
    id: "j-realign",
    op: "reads/realign",
    inputs: { paths: ["/fixture/gordon.bam"] },
  });
  const adaCoverage = makeJob({
    id: "j-ada-cov",
    op: "qc/coverage",
    inputs: { paths: ["/fixture/ada.cram"] },
  });
  const jobs = new Map<string, Job>([
    [realign.id, realign],
    [adaCoverage.id, adaCoverage],
  ]);
  const rail = activeWork(jobs.values(), people, inventory);

  // On Gordon's page, Gordon's realign banner hides j-realign, so sidebar falls back to Ada's running job.
  const onGordon = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "person", selection: gordon },
    "ready",
    people,
    [],
    undefined
  );
  assert.equal(onGordon.running?.job.id, "j-ada-cov");

  // On Ada's page, Ada's coverage job has no banner or being_made row, so sidebar still shows Gordon's prioritized job.
  const onAda = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "person", selection: ada },
    "ready",
    people,
    [],
    undefined
  );
  assert.equal(onAda.running?.job.id, "j-realign");

  // If only Ada's coverage job is running and we're on Ada's page, Ada's page has no progress bar for it,
  // so the sidebar remains the single progress view on screen.
  const onlyAdaJobs = new Map<string, Job>([[adaCoverage.id, adaCoverage]]);
  const onlyAdaRail = activeWork(onlyAdaJobs.values(), people, inventory);
  const onlyAdaOnAda = sidebarLiveWork(
    onlyAdaRail,
    { progress: (job) => job.progress },
    { activeScreen: "person", selection: ada },
    "ready",
    people,
    [],
    undefined
  );
  assert.equal(onlyAdaOnAda.running?.job.id, "j-ada-cov");
});

test("#2286: Jobs hides all running jobs, claimed main bars hide their jobs, and overlays restore sidebar visibility", () => {
  const realign = makeJob({ id: "j-realign", op: "reads/realign", inputs: { paths: ["/fixture/gordon.bam"] } });
  const refDownload = makeJob({ id: "j-ref", op: "ref/get", lane: "download" });
  const jobs = new Map<string, Job>([
    [realign.id, realign],
    [refDownload.id, refDownload],
  ]);
  const rail = activeWork(jobs.values(), people, inventory);

  const onJobs = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "jobs" },
    "ready",
    people,
    [],
    undefined
  );
  assert.equal(onJobs.running, undefined);

  // Claimed job on References/Tools/Convert is skipped; another running job still appears.
  const claimed = new Set<string>(["j-realign"]);
  const onToolWithClaim = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "other" },
    "ready",
    people,
    [],
    undefined,
    claimed
  );
  assert.equal(onToolWithClaim.running?.job.id, "j-ref");

  // When an overlay (Viewer or Program Tools) hides the underlying page, claims on that hidden page do not hide sidebar.
  const onOverlay = sidebarLiveWork(
    rail,
    { progress: (job) => job.progress },
    { activeScreen: "overlay" },
    "ready",
    people,
    [],
    undefined,
    claimed
  );
  assert.equal(onOverlay.running?.job.id, "j-realign");
});
