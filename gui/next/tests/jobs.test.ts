import assert from "node:assert/strict";
import test from "node:test";
import { decodeEvent, fraction, groupJobs, jobMayHaveStarted, JobRequestError, type Job } from "../src/jobs/api.ts";
import { summarizeStates } from "../src/jobs/states.ts";

test("#2053: a lost upstream response remains uncertain even with the unavailable code", () => {
  assert.equal(jobMayHaveStarted(new JobRequestError(503, "job_server_unavailable")), false);
  assert.equal(jobMayHaveStarted(new JobRequestError(502, "job_server_unavailable")), true);
});

test("Jobs keeps unexplained failures separate from attempts already rerun (#2000)", () => {
  const examples: Pick<Job, "id" | "status" | "rerun_of">[] = [
    { id: "interrupted", status: "interrupted" },
    { id: "failed", status: "failed" },
    { id: "again", status: "queued", rerun_of: "interrupted" },
    { id: "work", status: "running" },
    { id: "done", status: "succeeded" },
  ];
  const jobs = examples.map((job) => ({ op: "example-genome/list", created: "2026-01-01", ...job }));
  const { running, queued, attention, history } = groupJobs(jobs);
  assert.deepEqual(running.map((job) => job.id), ["work"]);
  assert.deepEqual(queued.map((job) => job.id), ["again"]);
  assert.deepEqual(attention.map((job) => job.id), ["failed"]);
  assert.deepEqual(history.map((job) => job.id), ["done", "interrupted"]);
});

test("A replayed measured step advances the bar, but a job boundary does not (#2001)", () => {
  const event = decodeEvent("id: 42\r\nevent: progress\r\ndata: {\"step\":\"align\",\"fraction\":0.6,\"fraction_scope\":\"step\"}");
  assert.equal(event?.type, "progress");
  if (event?.type !== "progress") return;
  assert.equal(event.progress.seq, 42);
  assert.equal(event.progress.step, "align");
  assert.equal(fraction(event.progress), 0.6);
  assert.equal(fraction({ stage: "start", fraction: 0 }), undefined);
  assert.equal(fraction({ step: "index" }), undefined);
});

test("Jobs separates active downloads while surfacing a failed download in Needs you", () => {
  const jobs: Job[] = [
    { id: "local", op: "ref/index", status: "running", created: "2026-01-01" },
    { id: "paused", op: "ref/library", lane: "download", status: "cancelled", created: "2026-01-01" },
    { id: "fetch", op: "ref/library", lane: "download", status: "running", created: "2026-01-02" },
    { id: "missing", op: "ref/clinvar", lane: "download", status: "failed", created: "2026-01-03" },
  ];
  const groups = groupJobs(jobs);
  assert.deepEqual(groups.running.map((job) => job.id), ["local"]);
  assert.deepEqual(groups.downloads.map((job) => job.id), ["fetch"]);
  assert.deepEqual(groups.attention.map((job) => job.id), ["missing"]);
  assert.deepEqual(groups.history.map((job) => job.id), ["paused"]);
});

test("States chooses the most recent outcome, not the most recently submitted job", () => {
  const jobs: Job[] = [
    { id: "earlier-start", op: "ref/library", status: "failed", created: "2026-01-01", finished: "2026-01-05" },
    { id: "later-start", op: "ref/index", status: "failed", created: "2026-01-02", finished: "2026-01-03" },
    { id: "same-finish", op: "ref/gtex", status: "failed", created: "2026-01-03", finished: "2026-01-05" },
    { id: "still-going", op: "ref/index", status: "running", created: "2026-01-03" },
  ];
  const states = summarizeStates(jobs);
  assert.equal(states.get("failed")?.latest.finished, "2026-01-05");
  assert.equal(states.get("failed")?.tied, 2);
  assert.equal(states.get("failed")?.count, 3);
  assert.equal(states.get("running")?.latest.id, "still-going");
  assert.equal(states.has("succeeded"), false);
});
