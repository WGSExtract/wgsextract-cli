import assert from "node:assert/strict";
import test from "node:test";
import { expectFulfilled, expectRejected, exploreSchedules, installControlledTimers } from "./schedule.ts";
import {
  backgroundJobs,
  createJobsApi,
  decodeEvent,
  decodeGlobalFrame,
  fraction,
  groupJobs,
  isBackgroundProbe,
  jobMayHaveStarted,
  jobsNeedingAttention,
  JobRequestError,
  onlineOnlyName,
  readOnlineOnlyDisclosure,
  userJobs,
  type Job,
} from "../src/jobs/api.ts";
import {
  ACTIVE_POLL_INTERVAL_MS,
  IDLE_BACKOFF_POLLS,
  IDLE_POLL_INTERVAL_MS,
  STREAM_RETRY_BASE_MS,
  STREAM_RETRY_MAX_MS,
  canOpenStream,
  nextPollDelayMs,
  recordStreamFailure,
  type StreamBackoffEntry,
} from "../src/jobs/polling.ts";
import type {
  Capabilities as GeneratedCapabilities,
  Estimate as GeneratedEstimate,
  Job as GeneratedJob,
  JobDetail as GeneratedJobDetail,
  OnlineOnlyDisclosure as GeneratedOnlineOnlyDisclosure,
} from "../../app/shared/generated/server-transport.ts";
import { diagnosticAdvice } from "../src/jobs/failure-advice.ts";
import {
  appendLogChunk,
  isCompatibleAppendGeneration,
  nextLogPollDelayMs,
  parseContentRangeTotal,
  parseLogOffset,
  readLogSnapshot,
} from "../src/jobs/log.ts";
import type { Capabilities, Estimate } from "../src/tools/api.ts";
import { jobTitle, savedRecipeSelector, savedRecipeSlug, toolHref } from "../src/jobs/details.ts";
import { needsPublicData, publicDataHref } from "../src/jobs/recovery.ts";
import { offlineRefHref } from "../src/tools/context.ts";
import { relatednessPairs, relatednessPeople, relatednessSamples } from "../src/jobs/relatedness.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { copyInventory, copyUsageText } from "../src/working-copies.ts";

test("#2009: somalier pairs use IBS0 for close relatives and withhold low-site estimates", () => {
  const pairs = relatednessPairs(
    [
      "#sample_a\tsample_b\trelatedness\tibs0\tibs2\tn\thom_concordance\texpected_relatedness",
      "A\tB\t0.51\t99\t9000\t10000\t0.98\t0.5",
      "A\tC\t0.49\t100\t8500\t10000\t0.85\t0",
      "A\tD\t-0.02\t400\t6500\t10000\t0.75\t-1",
      "B\tE\t0.99\t0\t9950\t10000\t1\t-1",
      "D\tE\t0.8\t0\t450\t499\t0.96\t0",
    ].join("\n")
  );
  assert.deepEqual(
    pairs?.map(({ b, estimate, expected, mismatch }) => [b, estimate, expected, mismatch]),
    [
      ["E", "same", undefined, false],
      ["E", "lowSites", 0, false],
      ["B", "parent", 0.5, false],
      ["C", "siblings", 0, true],
      ["D", "unrelated", undefined, false],
    ]
  );
  assert.equal(pairs?.find(({ b }) => b === "B")?.concordance, 0.98);
});

test("#2009: the saved CLI estimate wins over its rounded coefficient", () => {
  const pairs = relatednessPairs(
    [
      "sample_a\tsample_b\trelatedness\trelationship\tibs0\tibs2\tshared_sites\texpected_relatedness\tflagged",
      "A\tB\t0.090\tunrelated\t300\t8700\t10000\t0.2\ttrue",
      "A\tC\t0.810\tuncertain: a VCF's called sites only\t0\t900\t900\t0\tfalse",
    ].join("\n")
  );
  assert.deepEqual(
    pairs?.map(({ estimate, compared, mismatch }) => [estimate, compared, mismatch]),
    [
      ["calledOnly", false, false],
      ["unrelated", true, true],
    ]
  );
});

test("#2009: names follow Library input paths, without assigning a joint VCF's samples to its owner", () => {
  const file = (name: string, path: string): GenomeFile => ({
    id: path,
    name,
    path,
    tag: "CRAM",
    size_gb: 1,
    status: "ready",
  });
  const people: Person[] = [
    { id: "ada", name: "Ada", files: [file("dad.cram", "C:\\Genomes\\dad.cram")] },
    { id: "grace", name: "Grace", files: [file("joint.vcf", "/other/joint.vcf")] },
    { id: "simone", name: "Simone", files: [file("mom.cram", "/other/mom.cram")] },
    { id: "idris", name: "Idris", files: [file("mom.cram", "/archive/mom.cram")] },
  ];
  const samples =
    relatednessSamples(
      "sample\tinput\nRG_A12\tc:/genomes/dad.cram\nB\t/other/joint.vcf\nC\t/other/joint.vcf\nmom\t\n"
    ) ?? [];
  const names = relatednessPeople(samples, people, ["C:/genomes/dad.cram", "/other/joint.vcf", "/other/mom.cram"]);
  assert.deepEqual(
    [...names].map(([id, { person }]) => [id, person.name]),
    [
      ["RG_A12", "Ada"],
      ["mom", "Simone"],
    ]
  );
});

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
  const jobs = examples.map((job) => ({ op: "library/examples/get", created: "2026-01-01", ...job }));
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
    { id: "resolved", op: "health/pgs", status: "failed", created, analysis_key: "height" },
    { id: "different-score", op: "health/pgs", status: "failed", created, analysis_key: "bmi" },
    { id: "newer-failure", op: "health/pgs", status: "failed", created: later, analysis_key: "height" },
    { id: "success", op: "health/pgs", status: "succeeded", created: later, analysis_key: "height" },
    { id: "dismissed", op: "reads/index", status: "failed", created },
    { id: "ancestor", op: "reads/index", status: "failed", created },
    { id: "retry", op: "reads/index", status: "failed", created, rerun_of: "ancestor" },
    { id: "success-after-retry", op: "reads/index", status: "succeeded", created: later, rerun_of: "retry" },
  ];
  const { attention, history, resolved } = groupJobs(jobs, new Set(["dismissed"]));
  assert.deepEqual(
    attention.map(({ id }) => id),
    ["newer-failure", "different-score"]
  );
  assert.deepEqual(
    jobsNeedingAttention(jobs, new Set(["dismissed"])).map(({ id }) => id),
    ["newer-failure", "different-score"]
  );
  assert.deepEqual([...resolved].sort(), ["ancestor", "resolved", "retry"]);
  assert.ok(history.some(({ id }) => id === "dismissed"));
});

test("#2785: attention projection preserves stable ties without changing grouped history", () => {
  const jobs: Job[] = ["first", "second", "third"].map((id) => ({
    id,
    op: "reads/index",
    status: "failed",
    created: "2026-12-06T09:00:00Z",
    finished: "2026-12-06T10:00:00Z",
  }));
  const original = [...jobs];
  const dismissed = new Set(["first"]);
  assert.deepEqual(jobsNeedingAttention(jobs, dismissed), [jobs[2], jobs[1]]);
  assert.deepEqual(groupJobs(jobs, dismissed), {
    resolved: new Set(),
    running: [],
    queued: [],
    downloads: [],
    attention: [jobs[2], jobs[1]],
    history: [jobs[0]],
  });
  assert.deepEqual(groupJobs(jobs, new Set(jobs.map(({ id }) => id))).history, [...original].reverse());
  assert.deepEqual(jobs, original);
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
    { id: "paused", op: "ref/get", lane: "download", status: "cancelled", created: "2026-01-01" },
    { id: "fetch", op: "ref/get", lane: "download", status: "running", created: "2026-01-02" },
    { id: "missing", op: "data/get", lane: "download", status: "failed", created: "2026-01-03" },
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
    op: "reads/convert",
    status: "succeeded",
    created: "2026-01-01",
    finished: new Date(Date.UTC(2026, 0, index + 1)).toISOString(),
  }));
  const { history } = groupJobs(jobs);
  assert.equal(history.at(-1)?.id, "job-0");
  assert.equal(history[0]?.id, "job-59");
});

test("#2180: diagnosticAdvice routes vep_cache_missing to Reference data and missing FASTAs to Reference genomes", () => {
  const vepOnly = diagnosticAdvice({ code: "vep_cache_missing" });
  assert.equal(vepOnly?.href, "/next/references/data");
  const vepWithCollapsedAdvice = diagnosticAdvice({ code: "vep_cache_missing" }, { reason: "reference_missing" });
  assert.equal(vepWithCollapsedAdvice?.href, "/next/references/data");
  const missingFasta = diagnosticAdvice({ code: "reference_missing" }, { reason: "reference_missing" });
  assert.equal(missingFasta?.href, "/next/references/genomes");
  const mismatch = diagnosticAdvice({ code: "assembly_mismatch" }, { reason: "reference_mismatch" });
  assert.equal(mismatch?.href, "/next/references/genomes");
});

test("#2180: public-data fallback routes non-genome jobs to Reference data and ref/get to Reference genomes", () => {
  const cancelledMicroarray: Job = {
    id: "micro-1",
    op: "microarray/make",
    status: "cancelled",
    created: "2026-12-06",
    error: { code: "public_data_missing", message: "Cancelled because this batch needs Microarray targets." },
  };
  assert.equal(needsPublicData(cancelledMicroarray), true);
  assert.equal(publicDataHref(cancelledMicroarray), "/next/references/data");
  assert.equal(publicDataHref({ op: "health/pgs" }), "/next/references/data");
  assert.equal(publicDataHref({ op: "data/get" }), "/next/references/data");
  assert.equal(publicDataHref({ op: "ref/get" }), "/next/references/genomes");
  assert.equal(
    publicDataHref({ op: "ref/get", reference_download: { code: "hs38", library: "/ref" } }),
    "/next/references/genomes"
  );
  assert.equal(offlineRefHref("reads/align"), "/next/references/genomes");
  assert.equal(offlineRefHref("reads/realign"), "/next/references/genomes");
  assert.equal(offlineRefHref("ref/index"), "/next/references/genomes");
  assert.equal(offlineRefHref("ref/check"), "/next/references/genomes");
  assert.equal(offlineRefHref("annotate/vep"), "/next/references/data");
  assert.equal(offlineRefHref("microarray/make"), "/next/references/data");
});

test("#2181: jobTitle distinguishes ref/index dense-sa and ref/check count-ns modes", () => {
  assert.notEqual(jobTitle({ op: "ref/index" }), jobTitle({ op: "ref/index", recipe_selector: "dense-sa" }));
  assert.notEqual(jobTitle({ op: "ref/check" }), jobTitle({ op: "ref/check", recipe_selector: "count-ns" }));
  assert.equal(
    savedRecipeSlug({
      id: "c1",
      op: "ref/check",
      recipe_selector: "count-ns",
      status: "succeeded",
      created: "2026-01-01",
    }),
    "reference-n-counts"
  );
  assert.equal(
    savedRecipeSlug({
      id: "i1",
      op: "ref/index",
      recipe_selector: "dense-sa",
      status: "succeeded",
      created: "2026-01-01",
    }),
    "sort-index"
  );
  assert.equal(
    savedRecipeSelector({
      id: "i1",
      op: "ref/index",
      recipe_selector: "dense-sa",
      status: "succeeded",
      created: "2026-01-01",
    }),
    "dense-sa"
  );
  for (const [op, title] of [
    ["ref/list", "List dense suffix-array files"],
    ["ref/remove", "Remove dense suffix-array files"],
  ] as const) {
    const job: Job = { id: op, op, recipe_selector: "dense-sa", status: "succeeded", created: "2026-01-01" };
    assert.equal(jobTitle(job), title);
    assert.notEqual(jobTitle({ op }), title);
    assert.match(toolHref(op, savedRecipeSlug(job), savedRecipeSelector(job)) ?? "", /reference-files.*dense-sa/);
    assert.equal(toolHref(op), undefined);
    assert.equal(isBackgroundProbe(job), false);
  }
  const verifyJob: Job = { id: "v1", op: "ref/check", status: "succeeded", created: "2026-01-01" };
  assert.equal(toolHref(verifyJob.op, savedRecipeSlug(verifyJob), savedRecipeSelector(verifyJob)), undefined);
  const countNsJob: Job = {
    id: "c2",
    op: "ref/check",
    recipe_selector: "count-ns",
    status: "succeeded",
    created: "2026-01-01",
  };
  assert.match(
    toolHref(countNsJob.op, savedRecipeSlug(countNsJob), savedRecipeSelector(countNsJob)) ?? "",
    /reference-n-counts/
  );
});

test("#2223: onlineOnlyName formats structured disclosed filenames and falls back cleanly without parsing English text", () => {
  assert.equal(onlineOnlyName(undefined, "fallback", ["cloud.bam"]), "cloud.bam");
  assert.equal(onlineOnlyName(undefined, "fallback", ["a.bam", "a.bam.bai"]), "a.bam, a.bam.bai");
  assert.equal(onlineOnlyName("Make cloud.bam available on this device first.", "fallback"), "fallback");
  assert.equal(onlineOnlyName("Unexpected error", "fallback"), "fallback");
  assert.equal(onlineOnlyName(undefined, "fallback"), "fallback");
});

test("#2375: a changed online-only list names its files and only a well-formed digest approves it", () => {
  const digest = "c".repeat(64);
  const changed =
    "The online-only files or the unconfirmed reference changed since they were approved; review them again. Make a.bam available on this device first.";
  assert.equal(onlineOnlyName(changed, "fallback", ["a.bam", "a.bam.bai"]), "a.bam, a.bam.bai");
  // An older CLI names no references.
  assert.deepEqual(readOnlineOnlyDisclosure({ files: ["a.bam"], digest }), {
    files: ["a.bam"],
    references: [],
    digest,
  });
  assert.deepEqual(readOnlineOnlyDisclosure({ files: [], references: ["manifest.json"], digest }), {
    files: [],
    references: ["manifest.json"],
    digest,
  });
  for (const invalid of [
    undefined,
    { files: ["a.bam"] },
    { files: ["a.bam"], digest: "bad" },
    { files: [1], digest },
    { files: ["a.bam"], references: "manifest.json", digest },
  ]) {
    assert.equal(readOnlineOnlyDisclosure(invalid), undefined);
  }
});

test("#2644: polling keeps low-frequency discovery when idle and fast polling until streams are healthy", () => {
  // Recently opened or changed visible window stays responsive at 5 s before relaxing to 30 s.
  for (let idlePolls = 0; idlePolls < IDLE_BACKOFF_POLLS; idlePolls += 1) {
    assert.equal(
      nextPollDelayMs({
        started: true,
        aborted: false,
        hidden: false,
        disconnected: false,
        activeJobIds: [],
        healthyStreamIds: new Set(),
        unchangedIdlePolls: idlePolls,
      }),
      ACTIVE_POLL_INTERVAL_MS
    );
  }
  // Focused idle window with no recent changes reconciles at low frequency for cross-client discovery.
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: false,
      disconnected: false,
      activeJobIds: [],
      healthyStreamIds: new Set(),
      unchangedIdlePolls: IDLE_BACKOFF_POLLS,
    }),
    IDLE_POLL_INTERVAL_MS
  );
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: false,
      disconnected: false,
      activeJobIds: [],
      healthyStreamIds: new Set(),
    }),
    IDLE_POLL_INTERVAL_MS
  );
  // An allocated but not-yet-healthy stream does not suppress 5 s active polling.
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: false,
      disconnected: false,
      activeJobIds: ["job-1"],
      healthyStreamIds: new Set(),
    }),
    ACTIVE_POLL_INTERVAL_MS
  );
  // Once all active jobs have healthy streams, polling relaxes to low-frequency discovery.
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: false,
      disconnected: false,
      activeJobIds: ["job-1"],
      healthyStreamIds: new Set(["job-1"]),
    }),
    IDLE_POLL_INTERVAL_MS
  );
  // Disconnected uses active polling; hidden pauses polling.
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: false,
      disconnected: true,
      activeJobIds: [],
      healthyStreamIds: new Set(),
    }),
    ACTIVE_POLL_INTERVAL_MS
  );
  assert.equal(
    nextPollDelayMs({
      started: true,
      aborted: false,
      hidden: true,
      disconnected: false,
      activeJobIds: ["job-1"],
      healthyStreamIds: new Set(),
    }),
    undefined
  );
});

test("#2644: stream failures back off exponentially instead of looping immediately on 503 busy", () => {
  const backoff = new Map<string, StreamBackoffEntry>();
  const start = 10_000;
  assert.equal(canOpenStream(backoff, "job-1", start), true);

  const first = recordStreamFailure(backoff, "job-1", start);
  assert.equal(first.failures, 1);
  assert.equal(first.retryAt, start + STREAM_RETRY_BASE_MS);
  assert.equal(canOpenStream(backoff, "job-1", start + STREAM_RETRY_BASE_MS - 1), false);
  assert.equal(canOpenStream(backoff, "job-1", start + STREAM_RETRY_BASE_MS), true);

  const second = recordStreamFailure(backoff, "job-1", start + STREAM_RETRY_BASE_MS);
  assert.equal(second.failures, 2);
  assert.equal(second.retryAt, start + STREAM_RETRY_BASE_MS + STREAM_RETRY_BASE_MS * 2);

  // Repeated failures cap at STREAM_RETRY_MAX_MS.
  let latest = second;
  for (let i = 0; i < 6; i += 1) {
    latest = recordStreamFailure(backoff, "job-1", latest.retryAt);
  }
  const beforeCap = latest.retryAt;
  const capped = recordStreamFailure(backoff, "job-1", beforeCap);
  assert.equal(capped.retryAt - beforeCap, STREAM_RETRY_MAX_MS);
});

test("#2644: event stream enforces header timeout, heartbeat stall deadline, and keepalive resets", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  // 1) Hung fetch before response headers times out.
  globalThis.fetch = (_url, init) =>
    new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        const reason: unknown = init.signal?.reason;
        reject(reason instanceof Error ? reason : new Error("aborted"));
      });
    });
  const headerApi = createJobsApi(true, () => "", undefined, { headerMs: 40, heartbeatMs: 200 });
  await assert.rejects(
    () => headerApi.follow("job-hang", new AbortController().signal, () => undefined),
    /timed out waiting for headers/
  );

  // 2) Stalled body after headers rejects when no events or keepalives arrive.
  globalThis.fetch = () =>
    Promise.resolve(
      new Response(
        new ReadableStream<Uint8Array>({
          start() {
            // Intentionally never enqueue any bytes.
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } }
      )
    );
  let opened = 0;
  const stallApi = createJobsApi(true, () => "", undefined, { headerMs: 200, heartbeatMs: 40 });
  await assert.rejects(
    () =>
      stallApi.follow(
        "job-stall",
        new AbortController().signal,
        () => undefined,
        undefined,
        () => {
          opened += 1;
        }
      ),
    /stalled/
  );
  assert.equal(opened, 1);

  // 3) Keepalive comments reset the heartbeat deadline so a healthy quiet stream stays open.
  const encoder = new TextEncoder();
  globalThis.fetch = () =>
    Promise.resolve(
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            let count = 0;
            const interval = setInterval(() => {
              count += 1;
              if (count <= 3) {
                controller.enqueue(encoder.encode(": keepalive\n\n"));
              } else {
                clearInterval(interval);
                controller.enqueue(encoder.encode('id: 1\nevent: status\ndata: {"status":"succeeded"}\n\n'));
                controller.close();
              }
            }, 25);
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } }
      )
    );
  const statuses: string[] = [];
  const keepaliveApi = createJobsApi(true, () => "", undefined, { headerMs: 200, heartbeatMs: 70 });
  await keepaliveApi.follow("job-alive", new AbortController().signal, (event) => {
    if (event.type === "status") statuses.push(event.status);
  });
  assert.deepEqual(statuses, ["succeeded"]);
});

test("#2684: isBackgroundProbe separates internal query probes from user jobs and user queries", () => {
  const created = "2026-12-13T00:00:00Z";
  const all: Job[] = [
    { id: "run-1", op: "lineage/y", kind: "job", status: "running", created },
    {
      id: "user-query-with-input",
      op: "qc/coverage",
      kind: "query",
      status: "succeeded",
      created,
      inputs: { paths: ["/genomes/byron.cram"] },
    },
    {
      id: "user-query-with-surface",
      op: "lookup/variant",
      kind: "query",
      status: "succeeded",
      created,
      origin: { surface: "tools" },
    },
    { id: "probe-ref", op: "ref/status", kind: "query", status: "succeeded", created },
    { id: "probe-lib", op: "ref/list", status: "succeeded", created },
    { id: "probe-deps-list", op: "tools/list", status: "running", created },
    { id: "probe-deps-check", op: "tools/check", kind: "query", status: "succeeded", created },
    {
      id: "probe-automatic",
      op: "library/scan",
      kind: "query",
      status: "succeeded",
      created,
      origin: { surface: "automatic" },
    },
    { id: "probe-unattached-query", op: "report/diff", kind: "query", status: "succeeded", created },
  ];
  assert.deepEqual(
    userJobs(all).map((j) => j.id),
    ["run-1", "user-query-with-input", "user-query-with-surface"]
  );
  assert.deepEqual(
    backgroundJobs(all)
      .map((j) => j.id)
      .sort(),
    ["probe-automatic", "probe-deps-check", "probe-deps-list", "probe-lib", "probe-ref", "probe-unattached-query"]
  );
  const [runJob, inputQuery, surfaceQuery, probeRef] = all;
  assert.ok(runJob && inputQuery && surfaceQuery && probeRef);
  assert.equal(isBackgroundProbe(runJob), false);
  assert.equal(isBackgroundProbe(inputQuery), false);
  assert.equal(isBackgroundProbe(surfaceQuery), false);
  assert.equal(isBackgroundProbe(probeRef), true);

  // Explicit user origin (e.g. Tools-initiated tools/check) wins over the operation-name fallback,
  // while automatic origin or missing origin stays classified as background.
  const userDepsCheck: Job = {
    id: "user-deps-check",
    op: "tools/check",
    kind: "query",
    status: "running",
    created,
    origin: { surface: "tools" },
  };
  const autoDepsCheck: Job = {
    id: "auto-deps-check",
    op: "tools/check",
    kind: "query",
    status: "running",
    created,
    origin: { surface: "automatic" },
  };
  assert.equal(isBackgroundProbe(userDepsCheck), false);
  assert.equal(isBackgroundProbe(autoDepsCheck), true);
  assert.deepEqual(
    userJobs([userDepsCheck, autoDepsCheck]).map((j) => j.id),
    ["user-deps-check"]
  );
  assert.deepEqual(
    backgroundJobs([userDepsCheck, autoDepsCheck]).map((j) => j.id),
    ["auto-deps-check"]
  );
});

test("#2644: createJobsApi().follow stops delivering events immediately upon caller abort or heartbeat stall", async (t) => {
  const timers = installControlledTimers(t);
  const originalFetch = globalThis.fetch;
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 404 }));
  globalThis.fetch = (...args) => fetchImpl(...args);
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  let sawDeliveredTerminal = false;
  let sawStallRejection = false;

  const schedules = await exploreSchedules(({ hold }) => {
    timers.clearAll();
    const controller = new AbortController();
    const eventsAfterAbort: string[] = [];
    const seen: string[] = [];
    let stallFired = false;
    const encoder = new TextEncoder();

    fetchImpl = async (_input, init) => {
      await hold("headers:reply");
      if (init?.signal?.aborted) {
        const reason: unknown = init.signal.reason;
        throw reason instanceof Error ? reason : new DOMException("Aborted", "AbortError");
      }
      let sent = false;
      return new Response(
        new ReadableStream<Uint8Array>({
          async pull(stream) {
            if (sent) {
              stream.close();
              return;
            }
            sent = true;
            await hold("chunk:1");
            // Two blocks in one chunk: terminal status followed by a trailing progress frame.
            stream.enqueue(
              encoder.encode(
                'id: 1\nevent: status\ndata: {"status":"succeeded"}\n\nid: 2\nevent: progress\ndata: {"stage":"stale"}\n\n'
              )
            );
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } }
      );
    };

    const api = createJobsApi(true, () => "", undefined, { headerMs: 20_000, heartbeatMs: 45_000 });
    return {
      operations: {
        follow: () =>
          api.follow("j-stream", controller.signal, (event) => {
            if (controller.signal.aborted) eventsAfterAbort.push(event.type);
            seen.push(event.type);
            if (event.type === "status") controller.abort();
          }),
        abort: () => {
          controller.abort();
        },
        stallTimer: () => {
          stallFired = timers.fireNext();
        },
      },
      check(outcomes, trace) {
        assert.deepEqual(
          eventsAfterAbort,
          [],
          "aborted stream must never invoke update() on buffered or trailing blocks"
        );
        assert.ok(
          seen.filter((kind) => kind === "progress").length === 0,
          "trailing block after aborting on terminal status must not fire"
        );
        assert.equal(timers.pending().length, 0, "follow must clear header and heartbeat timers on exit");

        const abortIdx = trace.indexOf("abort:start");
        const stallIdx = trace.indexOf("stallTimer:start");
        const chunkIdx = trace.indexOf("chunk:1");
        if (chunkIdx !== -1 && chunkIdx < abortIdx && (!stallFired || chunkIdx < stallIdx)) {
          // Chunk arrived before external abort or stall: terminal status must be delivered, trailing progress skipped.
          expectFulfilled(outcomes.follow);
          assert.deepEqual(seen, ["status"], "terminal status event must be delivered when chunk wins");
          sawDeliveredTerminal = true;
        } else if (stallFired && stallIdx < abortIdx) {
          // Header or heartbeat timeout fired before external abort: follow must reject with timeout/stall error.
          const reason = expectRejected(outcomes.follow);
          assert.match(
            reason instanceof Error ? reason.message : String(reason),
            /timed out waiting for headers|stalled/
          );
          sawStallRejection = true;
        }
      },
    };
  });
  assert.ok(schedules > 1);
  assert.equal(sawDeliveredTerminal, true, "must verify terminal event delivery when chunk wins");
  assert.equal(sawStallRejection, true, "must verify rejection when header/heartbeat stall timer wins");
});

test("#2181: compact example-genome jobs title and classify every command without params", () => {
  const created = "2026-12-16T00:00:00Z";
  // Exact compact /api/next/jobs list-response shapes (no `params` field).
  const listJob: Job = { id: "ex-list", op: "library/examples/list", kind: "query", status: "succeeded", created };
  const downloadJob: Job = {
    id: "ex-dl",
    op: "library/examples/get",
    kind: "job",
    lane: "download",
    status: "running",
    created,
  };
  const statusJob: Job = {
    id: "tg-status",
    op: "library/examples/list",
    kind: "query",
    recipe_selector: "test-genome",
    status: "succeeded",
    created,
  };
  const installJob: Job = {
    id: "tg-install",
    op: "library/examples/get",
    kind: "job",
    lane: "download",
    recipe_selector: "test-genome",
    status: "running",
    created,
  };
  const deleteJob: Job = {
    id: "tg-delete",
    op: "library/examples/remove",
    kind: "job",
    destructive: true,
    recipe_selector: "test-genome",
    status: "succeeded",
    created,
  };
  assert.equal(jobTitle(listJob), "List example genomes");
  assert.equal(jobTitle(downloadJob), "Download example genome");
  assert.equal(jobTitle(statusJob), "Check test genome");
  assert.equal(jobTitle(installJob), "Test genome download");
  assert.equal(jobTitle(deleteJob), "Delete test genome");

  assert.equal(isBackgroundProbe(listJob), true);
  assert.equal(isBackgroundProbe(statusJob), true);
  assert.equal(isBackgroundProbe(downloadJob), false);
  assert.equal(isBackgroundProbe(installJob), false);
  assert.equal(isBackgroundProbe(deleteJob), false);
});

test("#2785: incremental job log helpers parse byte offsets, append bounded chunks, and back off when unchanged", () => {
  assert.equal(parseContentRangeTotal("bytes 0-9/10"), 10);
  assert.equal(parseContentRangeTotal("bytes */42"), 42);
  assert.equal(parseContentRangeTotal("invalid"), undefined);
  assert.equal(parseLogOffset(new Response("", { headers: { "x-wgse-log-offset": "128" } })), 128);
  assert.equal(parseLogOffset(new Response("", { headers: { "content-range": "bytes 10-19/20" } })), 20);
  assert.equal(parseLogOffset(new Response("")), undefined);

  const appended = appendLogChunk("line 1\n", "line 2\n", false);
  assert.deepEqual(appended, { text: "line 1\nline 2\n", truncated: false });
  assert.equal(nextLogPollDelayMs(0, 1_200, 8_000), 1_200);
  assert.equal(nextLogPollDelayMs(1, 1_200, 8_000), 2_400);
  assert.equal(nextLogPollDelayMs(2, 1_200, 8_000), 4_800);
  assert.equal(nextLogPollDelayMs(4, 1_200, 8_000), 8_000);
});

test("#2785: createJobsApi().log uses Range incremental tail (206 append, 416 unchanged) and list() honors ETag 304", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "tok" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });

  const ranges: Array<string | null> = [];
  const ifNoneMatches: Array<string | null> = [];
  let logCall = 0;
  let listCall = 0;
  globalThis.fetch = (input, init) => {
    const url =
      input instanceof URL ? `${input.pathname}${input.search}` : typeof input === "string" ? input : input.url;
    const headers = new Headers(init?.headers);
    if (url.includes("/log")) {
      ranges.push(headers.get("range"));
      logCall += 1;
      if (logCall === 1) {
        return Promise.resolve(
          new Response("first\n", {
            status: 200,
            headers: { "x-wgse-log-offset": "6" },
          })
        );
      }
      if (logCall === 2) {
        return Promise.resolve(
          new Response(null, {
            status: 416,
            headers: { "content-range": "bytes */6", "x-wgse-log-offset": "6" },
          })
        );
      }
      return Promise.resolve(
        new Response("second\n", {
          status: 206,
          headers: { "content-range": "bytes 6-12/13", "x-wgse-log-offset": "13" },
        })
      );
    }
    ifNoneMatches.push(headers.get("if-none-match"));
    listCall += 1;
    if (listCall === 1) {
      return Promise.resolve(
        Response.json(
          { jobs: [{ id: "j1", op: "qc/coverage", status: "succeeded", created: "2026-01-01" }], complete: true },
          { status: 200, headers: { etag: '"rev-1"' } }
        )
      );
    }
    return Promise.resolve(new Response(null, { status: 304 }));
  };

  const api = createJobsApi(false, () => "tok");
  const snap1 = await api.log("j1", new AbortController().signal);
  assert.equal(snap1.text, "first\n");
  assert.equal(snap1.offset, 6);
  assert.equal(snap1.unchanged, false);

  const snap2 = await api.log("j1", new AbortController().signal, snap1);
  assert.equal(snap2.text, "first\n");
  assert.equal(snap2.offset, 6);
  assert.equal(snap2.unchanged, true);

  const snap3 = await api.log("j1", new AbortController().signal, snap2);
  assert.equal(snap3.text, "first\nsecond\n");
  assert.equal(snap3.offset, 13);
  assert.equal(snap3.unchanged, false);
  assert.deepEqual(ranges, [null, "bytes=6-", "bytes=6-"]);

  const jobs1 = await api.list(new AbortController().signal, false);
  assert.equal(jobs1.length, 1);
  assert.equal(api.lastListUnchanged(), false);
  assert.equal(api.lastListComplete(), true);

  const jobs2 = await api.list(new AbortController().signal, false);
  assert.equal(jobs2.length, 1);
  assert.equal(api.lastListUnchanged(), true);
  assert.deepEqual(ifNoneMatches, [null, '"rev-1"']);
});

test("jobs API compares cached 304 lists with the last returned snapshot across connect URLs", async (t) => {
  const job: Job = { id: "j-connect", op: "qc/coverage", status: "succeeded", created: "2026-12-31" };
  const requests: Array<{ connect: boolean; etag: string | null }> = [];
  t.mock.method(globalThis, "fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : input, "http://localhost");
    const connect = url.searchParams.get("connect") === "1";
    const etag = connect ? '"with-job"' : '"empty"';
    const sent = new Headers(init?.headers).get("if-none-match");
    requests.push({ connect, etag: sent });
    return Promise.resolve(
      sent === etag
        ? new Response(null, { status: 304 })
        : Response.json({ jobs: connect ? [job] : [], complete: !connect }, { headers: { etag } })
    );
  });
  const api = createJobsApi(false, () => "tok");
  const signal = new AbortController().signal;
  const snapshots = new Map<boolean, Job[]>();
  for (const connect of [false, true, false, true]) {
    const listed = await api.list(signal, connect);
    assert.equal(api.lastListUnchanged(), false, "switching cached snapshots must update the store");
    assert.deepEqual(listed, connect ? [job] : []);
    assert.equal(api.lastListComplete(), !connect);
    const previous = snapshots.get(connect);
    if (previous) assert.equal(listed, previous, "cross-URL 304 still reuses its own cached array");
    snapshots.set(connect, listed);

    assert.equal(await api.list(signal, connect), listed, "same-URL 304 reuses the returned array");
    assert.equal(api.lastListUnchanged(), true, "same-URL 304 still avoids store reconciliation");
  }
  assert.deepEqual(requests, [
    { connect: false, etag: null },
    { connect: false, etag: '"empty"' },
    { connect: true, etag: null },
    { connect: true, etag: '"with-job"' },
    { connect: false, etag: '"empty"' },
    { connect: false, etag: '"empty"' },
    { connect: true, etag: '"with-job"' },
    { connect: true, etag: '"with-job"' },
  ]);
});

test("global status decoder preserves valid daemon times and omits missing or invalid times", () => {
  for (const status of ["succeeded", "failed", "cancelled", "interrupted"]) {
    for (const time of ["2026-12-31T12:00:00+00:00", undefined, null, "", "invalid-time", 123]) {
      const expected = {
        type: "status",
        jobId: "job-42",
        op: "qc/coverage",
        seq: 12,
        status,
        ...(typeof time === "string" && Number.isFinite(Date.parse(time)) ? { time } : {}),
      };
      const data = JSON.stringify({ type: "status", job_id: "job-42", op: "qc/coverage", status, time });
      assert.deepEqual(decodeGlobalFrame("status", data, "12"), expected);
      assert.deepEqual(decodeGlobalFrame("message", data, "12"), expected, "embedded status type keeps the time too");
    }
  }
});

test("#2785: createJobsApi().followGlobal decodes global SSE progress, status and removal updates and detects unsupported endpoints", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "tok" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });

  let requestedPath = "";
  let call = 0;
  const encoder = new TextEncoder();
  globalThis.fetch = (input) => {
    call += 1;
    requestedPath = input instanceof URL ? input.pathname : typeof input === "string" ? input : input.url;
    if (call === 2) {
      return Promise.resolve(new Response("not found", { status: 404 }));
    }
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            `id: 11\nevent: progress\ndata: ${JSON.stringify({
              job_id: "job-42",
              op: "qc/coverage",
              stage: "Running",
              fraction: 0.5,
            })}\n\n` +
              `id: 12\nevent: status\ndata: ${JSON.stringify({
                job_id: "job-42",
                op: "qc/coverage",
                status: "succeeded",
              })}\n\n` +
              `id: 13\nevent: removed\ndata: ${JSON.stringify({
                job_id: "job-42",
                op: "",
                type: "removed",
              })}\n\n`
          )
        );
        controller.close();
      },
    });
    return Promise.resolve(new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } }));
  };

  const api = createJobsApi(false, () => "tok");
  let opened = 0;
  const events: Array<{ type: string; jobId: string; seq?: number }> = [];
  const res1 = await api.followGlobal(
    new AbortController().signal,
    (update) => events.push({ type: update.type, jobId: update.jobId, seq: update.seq }),
    () => {
      opened += 1;
    }
  );
  assert.equal(requestedPath, "/api/next/jobs/events");
  assert.equal(opened, 1);
  assert.deepEqual(res1, {});
  assert.deepEqual(events, [
    { type: "progress", jobId: "job-42", seq: 11 },
    { type: "status", jobId: "job-42", seq: 12 },
    { type: "removed", jobId: "job-42", seq: 13 },
  ]);

  const res2 = await api.followGlobal(new AbortController().signal, () => undefined);
  assert.deepEqual(res2, { unsupported: true });
});

test("#2785: GUI Job, Estimate, Capabilities and OnlineOnlyDisclosure stay aligned with generated transport types", () => {
  const generatedJob: GeneratedJob = {
    id: "j-gen",
    op: "qc/coverage",
    kind: "job",
    status: "running",
    created: "2026-12-16T00:00:00Z",
    queue: { position: 1, reason: "analysis_slot" },
    invocation: { argv: ["wgsextract", "qc", "coverage"], shell: "posix", command: "wgsextract qc coverage" },
    working_copy: { bytes: 1024, idle_hours: 12 },
  };
  const guiJob: Job = {
    ...generatedJob,
    error: undefined,
    result: undefined,
  };

  const generatedDetail: GeneratedJobDetail = {
    id: "j-gen",
    op: "qc/coverage",
    kind: "job",
    status: "succeeded",
    created: "2026-12-16T00:00:00Z",
    supports_step_resume: true,
    warning_count: 1,
    output_count: 2,
    analysis_key: "coverage:hg38",
    reference_download: { code: "hs38", library: "/refs" },
  };
  const guiDetail: Job = { ...generatedDetail, error: undefined };

  const disclosure: GeneratedOnlineOnlyDisclosure = {
    files: ["cloud.bam"],
    references: [],
    digest: "b".repeat(64),
  };
  assert.deepEqual(readOnlineOnlyDisclosure(disclosure), disclosure);

  const checkCapabilities = (value: GeneratedCapabilities): Capabilities => value;
  const checkEstimate = (value: GeneratedEstimate): Estimate => ({ ...value, diagnostics: value.diagnostics });
  void guiJob;
  void guiDetail;
  void checkCapabilities;
  void checkEstimate;
});

test("#2785: createJobsApi().log preserves split partial lines, held-back UTF-8, and split CRLF without synthetic newlines", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "tok" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });

  const seenRanges: Array<string | null> = [];
  const seenGens: Array<string | null> = [];
  let call = 0;
  const gen = "v1-3-0123456789abcdef0123456789abcdef";

  globalThis.fetch = (_input, init) => {
    const headers = new Headers(init?.headers);
    seenRanges.push(headers.get("range"));
    seenGens.push(headers.get("x-wgse-log-generation"));
    call += 1;
    if (call === 1) {
      // Partial line "hel" (NO synthetic trailing newline) with byte 3 held back for incomplete UTF-8.
      return Promise.resolve(
        new Response("hel", {
          status: 200,
          headers: { "x-wgse-log-offset": "3", "x-wgse-log-generation": gen },
        })
      );
    }
    if (call === 2) {
      // Server still holds back trailing incomplete UTF-8 byte (size=4, offset=3) -> 416 must NOT skip byte 3!
      return Promise.resolve(
        new Response(null, {
          status: 416,
          headers: { "content-range": "bytes */4", "x-wgse-log-offset": "3", "x-wgse-log-generation": gen },
        })
      );
    }
    if (call === 3) {
      // UTF-8 rune completed ("élo") while trailing '\r' at byte 7 is held back.
      return Promise.resolve(
        new Response("élo", {
          status: 206,
          headers: { "content-range": "bytes 3-6/8", "x-wgse-log-offset": "7", "x-wgse-log-generation": gen },
        })
      );
    }
    // Split "\r" + "\nnext\n" normalized into single "\nnext\n".
    return Promise.resolve(
      new Response("\nnext\n", {
        status: 206,
        headers: { "content-range": "bytes 7-13/14", "x-wgse-log-offset": "14", "x-wgse-log-generation": gen },
      })
    );
  };

  const api = createJobsApi(false, () => "tok");
  const s1 = await api.log("j-split", new AbortController().signal);
  assert.equal(s1.text, "hel");
  assert.equal(s1.offset, 3);
  assert.equal(s1.generation, gen);

  const s2 = await api.log("j-split", new AbortController().signal, s1);
  assert.equal(s2.unchanged, true);
  assert.equal(s2.offset, 3, "416 with held-back trailing byte must not advance offset to Content-Range total");

  const s3 = await api.log("j-split", new AbortController().signal, s2);
  assert.equal(s3.text, "helélo");
  assert.equal(s3.offset, 7);

  const s4 = await api.log("j-split", new AbortController().signal, s3);
  assert.equal(s4.text, "helélo\nnext\n");
  assert.equal(s4.offset, 14);
  assert.deepEqual(seenRanges, [null, "bytes=3-", "bytes=3-", "bytes=7-"]);
  assert.deepEqual(seenGens, [null, gen, gen, gen]);
});

test("#2785: createJobsApi().log resets cleanly on equal-size and larger log rotation via X-WGSE-Log-Generation", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "tok" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });

  const genA = "v1-10-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const genB = "v1-10-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
  const genC = "v1-25-cccccccccccccccccccccccccccccccc";
  const sentGenerations: Array<string | null> = [];
  let call = 0;

  globalThis.fetch = (_input, init) => {
    const headers = new Headers(init?.headers);
    sentGenerations.push(headers.get("x-wgse-log-generation"));
    call += 1;
    if (call === 1) {
      return Promise.resolve(
        new Response("old-log-1\n", {
          status: 200,
          headers: { "x-wgse-log-offset": "10", "x-wgse-log-generation": genA },
        })
      );
    }
    if (call === 2) {
      // Equal-size rotation: server detects generation mismatch and answers 200 OK with fresh file.
      return Promise.resolve(
        new Response("new-log-2\n", {
          status: 200,
          headers: { "x-wgse-log-offset": "10", "x-wgse-log-generation": genB },
        })
      );
    }
    if (call === 3) {
      // Defense-in-depth: even if a server answers 206 for a larger rotated file with a new generation,
      // client rejects the mismatched delta and falls back to a clean full snapshot GET.
      return Promise.resolve(
        new Response("stale-tail-only\n", {
          status: 206,
          headers: { "content-range": "bytes 10-24/25", "x-wgse-log-offset": "25", "x-wgse-log-generation": genC },
        })
      );
    }
    return Promise.resolve(
      new Response("larger rotated log file!\n", {
        status: 200,
        headers: { "x-wgse-log-offset": "25", "x-wgse-log-generation": genC },
      })
    );
  };

  const api = createJobsApi(false, () => "tok");
  const s1 = await api.log("j-rot", new AbortController().signal);
  assert.equal(s1.text, "old-log-1\n");
  assert.equal(s1.generation, genA);

  const s2 = await api.log("j-rot", new AbortController().signal, s1);
  assert.equal(s2.text, "new-log-2\n");
  assert.equal(s2.offset, 10);
  assert.equal(s2.generation, genB);
  assert.equal(s2.unchanged, false);

  const s3 = await api.log("j-rot", new AbortController().signal, s2);
  assert.equal(s3.text, "larger rotated log file!\n");
  assert.equal(s3.offset, 25);
  assert.equal(s3.generation, genC);
  assert.equal(s3.unchanged, false);
  assert.deepEqual(sentGenerations, [null, genA, genB, null]);
});

test("#2785: createJobsApi().log handles v2 cursor-bound generations across same-inode overwrites, appends, and 416 unchanged", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "tok" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
    else (globalThis as Record<string, unknown>).window = originalWindow;
    if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
    else (globalThis as Record<string, unknown>).document = originalDocument;
    if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
    else (globalThis as Record<string, unknown>).location = originalLocation;
  });

  const fileA = "11111111111111111111111111111111";
  const fileB = "22222222222222222222222222222222";
  const genInitial = `v2:${fileA}:11:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:11:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`;
  const genEqual = `v2:${fileA}:11:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb:11:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`;
  const genLarger = `v2:${fileA}:23:cccccccccccccccccccccccccccccccc:23:cccccccccccccccccccccccccccccccc`;
  const genAppend = `v2:${fileA}:28:dddddddddddddddddddddddddddddddd:28:dddddddddddddddddddddddddddddddd`;
  const genRotated206 = `v2:${fileB}:33:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee:33:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee`;

  // Unit-check v2 append compatibility directly (including 256-byte prefix mismatch and fileId change).
  assert.equal(isCompatibleAppendGeneration(genLarger, genAppend, 23, 28), true);
  assert.equal(isCompatibleAppendGeneration(genAppend, genRotated206, 28, 33), false);
  assert.equal(
    isCompatibleAppendGeneration(
      `v2:${fileA}:256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:300:11111111111111111111111111111111`,
      `v2:${fileA}:256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:310:22222222222222222222222222222222`,
      300,
      310
    ),
    true
  );
  assert.equal(
    isCompatibleAppendGeneration(
      `v2:${fileA}:256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:300:11111111111111111111111111111111`,
      `v2:${fileA}:256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb:310:22222222222222222222222222222222`,
      300,
      310
    ),
    false
  );

  const sentRanges: Array<string | null> = [];
  const sentGenerations: Array<string | null> = [];
  let call = 0;

  globalThis.fetch = (_input, init) => {
    const headers = new Headers(init?.headers);
    sentRanges.push(headers.get("range"));
    sentGenerations.push(headers.get("x-wgse-log-generation"));
    call += 1;
    if (call === 1) {
      return Promise.resolve(
        new Response("header\nold\n", {
          status: 200,
          headers: { "x-wgse-log-offset": "11", "x-wgse-log-generation": genInitial },
        })
      );
    }
    if (call === 2) {
      // Unchanged -> 416 with matching v2 token.
      return Promise.resolve(
        new Response(null, {
          status: 416,
          headers: { "content-range": "bytes */11", "x-wgse-log-offset": "11", "x-wgse-log-generation": genInitial },
        })
      );
    }
    if (call === 3) {
      // 1. Same-inode, same-prefix, equal-size overwrite ("header\nold\n" -> "header\nnew\n") -> 200 OK reset.
      return Promise.resolve(
        new Response("header\nnew\n", {
          status: 200,
          headers: { "x-wgse-log-offset": "11", "x-wgse-log-generation": genEqual },
        })
      );
    }
    if (call === 4) {
      // 2. Same-inode, same-prefix, larger overwrite ("header\nnew\n" -> "header\nnew-longer-line\n") -> 200 OK reset.
      return Promise.resolve(
        new Response("header\nnew-longer-line\n", {
          status: 200,
          headers: { "x-wgse-log-offset": "23", "x-wgse-log-generation": genLarger },
        })
      );
    }
    if (call === 5) {
      // 3. Normal append ("more\n") -> 206 with advanced v2 cursor token MUST be accepted incrementally (no full GET!).
      return Promise.resolve(
        new Response("more\n", {
          status: 206,
          headers: { "content-range": "bytes 23-27/28", "x-wgse-log-offset": "28", "x-wgse-log-generation": genAppend },
        })
      );
    }
    if (call === 6) {
      // Unchanged after append -> 416 with the advanced v2 token.
      return Promise.resolve(
        new Response(null, {
          status: 416,
          headers: { "content-range": "bytes */28", "x-wgse-log-offset": "28", "x-wgse-log-generation": genAppend },
        })
      );
    }
    if (call === 7) {
      // Defense-in-depth: 206 with different v2 fileId triggers fallback full GET.
      return Promise.resolve(
        new Response("tail\n", {
          status: 206,
          headers: {
            "content-range": "bytes 28-32/33",
            "x-wgse-log-offset": "33",
            "x-wgse-log-generation": genRotated206,
          },
        })
      );
    }
    return Promise.resolve(
      new Response("header\nreplaced-file-full-content\n", {
        status: 200,
        headers: { "x-wgse-log-offset": "33", "x-wgse-log-generation": genRotated206 },
      })
    );
  };

  const api = createJobsApi(false, () => "tok");
  const s1 = await api.log("j-v2", new AbortController().signal);
  assert.equal(s1.text, "header\nold\n");
  assert.equal(s1.offset, 11);
  assert.equal(s1.generation, genInitial);

  const s2 = await api.log("j-v2", new AbortController().signal, s1);
  assert.equal(s2.unchanged, true);
  assert.equal(s2.text, "header\nold\n");
  assert.equal(s2.offset, 11);
  assert.equal(s2.generation, genInitial);

  const s3 = await api.log("j-v2", new AbortController().signal, s2);
  assert.equal(s3.unchanged, false);
  assert.equal(s3.text, "header\nnew\n");
  assert.equal(s3.offset, 11);
  assert.equal(s3.generation, genEqual);

  const s4 = await api.log("j-v2", new AbortController().signal, s3);
  assert.equal(s4.unchanged, false);
  assert.equal(s4.text, "header\nnew-longer-line\n");
  assert.equal(s4.offset, 23);
  assert.equal(s4.generation, genLarger);

  const s5 = await api.log("j-v2", new AbortController().signal, s4);
  assert.equal(s5.unchanged, false);
  assert.equal(s5.text, "header\nnew-longer-line\nmore\n");
  assert.equal(s5.offset, 28);
  assert.equal(s5.generation, genAppend);

  const s6 = await api.log("j-v2", new AbortController().signal, s5);
  assert.equal(s6.unchanged, true);
  assert.equal(s6.text, "header\nnew-longer-line\nmore\n");
  assert.equal(s6.offset, 28);
  assert.equal(s6.generation, genAppend);

  const s7 = await api.log("j-v2", new AbortController().signal, s6);
  assert.equal(s7.unchanged, false);
  assert.equal(s7.text, "header\nreplaced-file-full-content\n");
  assert.equal(s7.offset, 33);
  assert.equal(s7.generation, genRotated206);

  assert.deepEqual(sentRanges, [
    null,
    "bytes=11-",
    "bytes=11-",
    "bytes=11-",
    "bytes=23-",
    "bytes=28-",
    "bytes=28-",
    null,
  ]);
  assert.deepEqual(sentGenerations, [null, genInitial, genInitial, genEqual, genLarger, genAppend, genAppend, null]);
});

test("#3159: event IDs must be safe integers before becoming sequence cursors", async () => {
  const { decodeFrame, decodeGlobalFrame } = await import("../src/jobs/api.ts");
  for (const id of ["9007199254740992", "9".repeat(400), "12junk", "-1"]) {
    const local = decodeFrame("progress", '{"stage":"align"}', id);
    assert.equal(local?.type === "progress" ? local.progress.seq : null, undefined, id);
    assert.equal(decodeGlobalFrame("progress", '{"job_id":"j1","stage":"align"}', id)?.seq, undefined, id);
  }
  assert.equal(decodeGlobalFrame("progress", '{"job_id":"j1"}', "9007199254740991")?.seq, Number.MAX_SAFE_INTEGER);
});
