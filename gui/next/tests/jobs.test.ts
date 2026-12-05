import assert from "node:assert/strict";
import test from "node:test";
import { decodeEvent, fraction, groupJobs, jobMayHaveStarted, JobRequestError, type Job } from "../src/jobs/api.ts";
import { readLogSnapshot } from "../src/jobs/log.ts";
import { copyInventory, copyUsageText } from "../src/working-copies.ts";

test("Job output keeps the newest bounded text without splitting a Unicode character", async () => {
  const max = 256 * 1024;
  const suffix = "x".repeat(max - 1);
  const snapshot = await readLogSnapshot(new Response(`old output🧬${suffix}`));
  assert.deepEqual(snapshot, { text: suffix, truncated: true });
  const omitted = new Response("last line\n", { headers: { "x-wgse-log-truncated": "1" } });
  assert.deepEqual(await readLogSnapshot(omitted), { text: "last line\n", truncated: true });
});

test("#2083: working-copy names omit source folders on either desktop OS", () => {
  const copies = ["/private/archive/a.cram", "D:\\private\\archive\\b.bam"].map((source) => ({
    id: source.at(-1) ?? "",
    source,
    bytes: 42,
    last_used: 123,
    in_use: true,
  }));
  const inventory = copyInventory({ idle_hours: 0, copies });
  assert.deepEqual(
    inventory.copies.map(({ name }) => name),
    ["a.cram", "b.bam"]
  );
  assert.doesNotMatch(JSON.stringify(inventory), /private/);
});

test("#2083: job details distinguish immediate idle eviction from unreported copy use", () => {
  const labels = { jobUsage: "Working copy on SSD: %{size}, removed after %{hours} h idle." };
  assert.equal(copyUsageText(labels, undefined), undefined);
  assert.match(copyUsageText(labels, { bytes: 2e9, idle_hours: 0 }) ?? "", /2\s+GB, removed after 0 h idle/);
});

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
  assert.deepEqual(
    running.map((job) => job.id),
    ["work"]
  );
  assert.deepEqual(
    queued.map((job) => job.id),
    ["again"]
  );
  assert.deepEqual(
    attention.map((job) => job.id),
    ["failed"]
  );
  assert.deepEqual(
    history.map((job) => job.id),
    ["done", "interrupted"]
  );
});

test("#2009: only later, matching successes resolve independent attempts", () => {
  const created = "2026-01-01T04:20:00Z";
  const later = "2026-01-01T04:25:00Z";
  const jobs: Job[] = [
    { id: "resolved", op: "score/pgs", status: "failed", created, analysis_key: "height" },
    { id: "different-score", op: "score/pgs", status: "failed", created, analysis_key: "bmi" },
    { id: "newer-failure", op: "score/pgs", status: "failed", created: later, analysis_key: "height" },
    { id: "success", op: "score/pgs", status: "succeeded", created: later, analysis_key: "height" },
    { id: "dismissed", op: "bam/index", status: "failed", created },
    { id: "ancestor", op: "bam/index", status: "failed", created },
    { id: "retry", op: "bam/index", status: "failed", created, rerun_of: "ancestor" },
    { id: "success-after-retry", op: "bam/index", status: "succeeded", created: later, rerun_of: "retry" },
  ];
  const { attention, history, resolved } = groupJobs(jobs, new Set(["dismissed"]));
  assert.deepEqual(
    attention.map(({ id }) => id),
    ["newer-failure", "different-score"]
  );
  assert.deepEqual([...resolved].sort(), ["ancestor", "resolved", "retry"]);
  assert.ok(history.some(({ id }) => id === "dismissed"));
});

test("A replayed measured step advances the bar, but a job boundary does not (#2001)", () => {
  const event = decodeEvent(
    'id: 42\r\nevent: progress\r\ndata: {"step":"align","fraction":0.6,"fraction_scope":"step"}'
  );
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
  assert.deepEqual(
    groups.running.map((job) => job.id),
    ["local"]
  );
  assert.deepEqual(
    groups.downloads.map((job) => job.id),
    ["fetch"]
  );
  assert.deepEqual(
    groups.attention.map((job) => job.id),
    ["missing"]
  );
  assert.deepEqual(
    groups.history.map((job) => job.id),
    ["paused"]
  );
});

test("#2101: older retained job links are still available past the former 50-job cutoff", () => {
  const jobs: Job[] = Array.from({ length: 60 }, (_, index) => ({
    id: `job-${index}`,
    op: "bam/to-cram",
    status: "succeeded",
    created: "2026-01-01",
    finished: new Date(Date.UTC(2026, 0, index + 1)).toISOString(),
  }));
  const { history } = groupJobs(jobs);
  assert.equal(history.at(-1)?.id, "job-0");
  assert.equal(history[0]?.id, "job-59");
});
