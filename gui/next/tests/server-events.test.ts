import assert from "node:assert/strict";
import test from "node:test";
import { createBeingMadeWatchers } from "../src/being-made-watchers.ts";
import { watchJob, type JobUpdate, type Library } from "../src/library.ts";
import { streamServerEventsOnce, watchServerEvents } from "../src/server-events.ts";
import * as formValidation from "../src/tools/form-validation.ts";
import { exploreSchedules, installControlledTimers } from "./schedule.ts";

const installedEnvironments = new WeakSet<test.TestContext>();

function installMockEnvironment(
  t: test.TestContext,
  handler: (path: string, init?: RequestInit) => Response | Promise<Response>
) {
  if (!installedEnvironments.has(t)) {
    installedEnvironments.add(t);
    const originalFetch = globalThis.fetch;
    const originalWindow = (globalThis as Record<string, unknown>).window;
    const originalDocument = (globalThis as Record<string, unknown>).document;
    const originalLocation = (globalThis as Record<string, unknown>).location;
    t.after(() => {
      globalThis.fetch = originalFetch;
      if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
      else (globalThis as Record<string, unknown>).window = originalWindow;
      if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
      else (globalThis as Record<string, unknown>).document = originalDocument;
      if (originalLocation === undefined) delete (globalThis as Record<string, unknown>).location;
      else (globalThis as Record<string, unknown>).location = originalLocation;
    });
  }
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "test-token" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  globalThis.fetch = (input, init) => {
    const parsed =
      input instanceof URL ? input : new URL(typeof input === "string" ? input : input.url, "http://127.0.0.1:8787");
    return Promise.resolve(handler(`${parsed.pathname}${parsed.search}`, init));
  };
}

function captureTimers(t: test.TestContext, maxScheduled = 15) {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const delays: number[] = [];
  const cancelled = new Set<number>();
  let nextId = 1;
  let overflowed = false;

  globalThis.setTimeout = ((callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]) => {
    const id = nextId++;
    delays.push(Number(delay ?? 0));
    if (delays.length > maxScheduled) {
      overflowed = true;
      return id as unknown as ReturnType<typeof setTimeout>;
    }
    queueMicrotask(() => {
      if (!cancelled.has(id)) callback(...args);
    });
    return id as unknown as ReturnType<typeof setTimeout>;
  }) as typeof setTimeout;

  globalThis.clearTimeout = ((id?: ReturnType<typeof setTimeout>) => {
    if (typeof id === "number") cancelled.add(id);
  }) as typeof clearTimeout;

  t.after(() => {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  });

  return {
    delays,
    wasOverflowed: () => overflowed,
    flush: async () => {
      for (let i = 0; i < 60; i += 1) {
        await new Promise((resolve) => originalSetTimeout(resolve, 1));
      }
    },
  };
}

function emptyEventStream(): Response {
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        controller.close();
      },
    }),
    { status: 200, headers: { "content-type": "text/event-stream" } }
  );
}

test("#2648: watchServerEvents applies exponential backoff and stops after bounded attempts on 5xx", async (t) => {
  let requests = 0;
  installMockEnvironment(t, () => {
    requests += 1;
    return new Response("busy", { status: 503 });
  });
  const timers = captureTimers(t, 12);
  let disconnects = 0;
  let stopReason: string | undefined;

  const stop = watchServerEvents(
    "/v1/jobs/j-503/events",
    () => {},
    () => {
      disconnects += 1;
    },
    {
      onStop: (reason) => {
        stopReason = reason;
      },
    }
  );
  await timers.flush();
  stop();

  assert.equal(timers.wasOverflowed(), false, "watchServerEvents must not loop forever on 503");
  assert.equal(stopReason, "exhausted");
  assert.equal(requests, 9);
  assert.equal(disconnects, 9);
  assert.deepEqual(timers.delays, [1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000, 30_000]);
});

test("#2648: watchServerEvents applies exponential backoff and stops after bounded attempts on immediate EOF", async (t) => {
  let requests = 0;
  installMockEnvironment(t, () => {
    requests += 1;
    return emptyEventStream();
  });
  const timers = captureTimers(t, 12);
  let stopReason: string | undefined;

  const stop = watchServerEvents(
    "/v1/jobs/j-eof/events",
    () => {},
    () => {},
    {
      onStop: (reason) => {
        stopReason = reason;
      },
    }
  );
  await timers.flush();
  stop();

  assert.equal(timers.wasOverflowed(), false, "watchServerEvents must not loop forever on immediate EOF");
  assert.equal(stopReason, "exhausted");
  assert.equal(requests, 9);
  assert.equal(timers.delays[0], 1_000);
  assert.equal(timers.delays[1], 2_000);
  assert.equal(timers.delays[2], 4_000);
});

test("#2648: watchJob reconciles terminal status on 4xx/EOF and cleans up missing 404 watchers", async (t) => {
  const seenUrls: string[] = [];
  installMockEnvironment(t, (url) => {
    seenUrls.push(url);
    if (url.endsWith("/events")) {
      return new Response("gone", { status: 404 });
    }
    if (url === "/v1/jobs/j-finished") {
      return new Response(JSON.stringify({ id: "j-finished", status: "succeeded" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response("not found", { status: 404 });
  });
  const timers = captureTimers(t, 12);

  // Case 1: SSE returns 404, but GET /v1/jobs/:id reports succeeded -> finished("succeeded") fires.
  let terminalStatus: string | undefined;
  let stoppedFinished = 0;
  const stopFinished = watchJob(
    "j-finished",
    () => {},
    (status) => {
      terminalStatus = status;
    },
    () => {
      stoppedFinished += 1;
    }
  );
  await timers.flush();
  stopFinished();

  assert.equal(terminalStatus, "succeeded");
  assert.equal(stoppedFinished, 0);
  assert.ok(seenUrls.includes("/v1/jobs/j-finished"));

  // Case 2: Both SSE and GET /v1/jobs/:id return 404 -> onStopped fires so libraryJobWatchers cleans up.
  let missingFinished = 0;
  let missingStopped = 0;
  const stopMissing = watchJob(
    "j-missing",
    () => {},
    () => {
      missingFinished += 1;
    },
    () => {
      missingStopped += 1;
    }
  );
  await timers.flush();
  stopMissing();

  assert.equal(missingFinished, 0);
  assert.equal(missingStopped, 1);
  assert.equal(timers.delays.length, 0);
});

function sseStreamThenError(payload: string): Response {
  const bytes = new TextEncoder().encode(payload);
  let sent = false;
  return new Response(
    new ReadableStream<Uint8Array>({
      pull(controller) {
        if (!sent) {
          sent = true;
          controller.enqueue(bytes);
          return;
        }
        controller.error(new TypeError("socket reset"));
      },
    }),
    { status: 200, headers: { "content-type": "text/event-stream" } }
  );
}

test("#2648: watchServerEvents resets retry budget and backoff across >8 healthy event and keepalive connections ending in read errors", async (t) => {
  let attempt = 0;
  installMockEnvironment(t, () => {
    attempt += 1;
    if (attempt <= 5) {
      return sseStreamThenError(`id: ${attempt}\nevent: progress\ndata: {"stage":"step-${attempt}"}\n\n`);
    }
    if (attempt <= 10) {
      return sseStreamThenError(": keepalive\n\n");
    }
    return new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('id: 11\nevent: status\ndata: {"status":"succeeded"}\n\n'));
          controller.close();
        },
      }),
      { status: 200, headers: { "content-type": "text/event-stream" } }
    );
  });
  const timers = captureTimers(t, 20);
  const events: string[] = [];
  let stopReason: string | undefined;
  let stop = () => {};

  stop = watchServerEvents(
    "/v1/jobs/j-long/events",
    (event, data) => {
      events.push(`${event}:${data}`);
      if (event === "status") stop();
    },
    () => {},
    {
      onStop: (reason) => {
        stopReason = reason;
      },
    }
  );
  await timers.flush();
  stop();

  assert.equal(timers.wasOverflowed(), false);
  assert.equal(stopReason, undefined, "healthy long-running stream must not exhaust its retry budget");
  assert.equal(attempt, 11);
  assert.equal(events.length, 6);
  assert.equal(events.at(-1), 'status:{"status":"succeeded"}');
  assert.deepEqual(
    timers.delays,
    Array.from({ length: 10 }, () => 1_000),
    "each healthy event or keepalive must reset backoff to baseDelayMs"
  );
});

test("#2648: watchJob falls back to cancellable status polling after 503 SSE exhaustion when job is running until succeeded", async (t) => {
  let eventRequests = 0;
  let statusRequests = 0;
  installMockEnvironment(t, (url) => {
    if (url === "/v1/jobs/j-sat/events") {
      eventRequests += 1;
      return new Response("wait slots full", { status: 503 });
    }
    if (url === "/v1/jobs/j-sat") {
      statusRequests += 1;
      // Stay running through all SSE disconnects plus one fallback poll, then succeed.
      if (statusRequests <= 10) {
        return new Response(
          JSON.stringify({
            id: "j-sat",
            status: statusRequests === 1 ? "queued" : "running",
            progress: { stage: "align", fraction: 0.5 },
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ id: "j-sat", status: "succeeded" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response("not found", { status: 404 });
  });
  const timers = captureTimers(t, 25);
  const updates: JobUpdate[] = [];
  let terminal: string | undefined;
  let stopped = 0;

  const stop = watchJob(
    "j-sat",
    (progress) => {
      updates.push(progress);
    },
    (status) => {
      terminal = status;
    },
    {
      pollIntervalMs: 5_000,
      onStopped: () => {
        stopped += 1;
      },
    }
  );
  await timers.flush();
  stop();

  assert.equal(timers.wasOverflowed(), false);
  assert.equal(eventRequests, 9, "SSE retries remain bounded at 1 initial + 8 retries");
  assert.equal(terminal, "succeeded");
  assert.equal(stopped, 0, "active job must not be abandoned via onStopped");
  assert.ok(updates.some((entry) => entry.stage === "align" && entry.fraction === 0.5));
  assert.ok(timers.delays.includes(5_000), "fallback status polling schedules low-frequency polls");
});

test("#2648: watchJob fallback status polling stops cleanly when cancelled", async (t) => {
  let statusRequests = 0;
  let stopWatcher = () => {};
  installMockEnvironment(t, (url) => {
    if (url === "/v1/jobs/j-cancel/events") {
      return new Response("wait slots full", { status: 503 });
    }
    if (url === "/v1/jobs/j-cancel") {
      statusRequests += 1;
      if (statusRequests === 10) {
        queueMicrotask(() => stopWatcher());
      }
      return new Response(JSON.stringify({ id: "j-cancel", status: "running" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response("not found", { status: 404 });
  });
  const timers = captureTimers(t, 25);
  let terminal: string | undefined;
  let stopped = 0;

  stopWatcher = watchJob(
    "j-cancel",
    () => {},
    (status) => {
      terminal = status;
    },
    {
      pollIntervalMs: 5_000,
      onStopped: () => {
        stopped += 1;
      },
    }
  );
  await timers.flush();

  assert.equal(terminal, undefined);
  assert.equal(stopped, 0);
  assert.equal(statusRequests, 10, "cancelling teardown halts subsequent status polls");
});

test("#2648: being-made watcher manager cools down persistent stale 404 rows instead of looping", async (t) => {
  const { createBeingMadeWatchers } = await import("../src/being-made-watchers.ts");
  installMockEnvironment(t, () => new Response("not found", { status: 404 }));
  const timers = captureTimers(t, 12);
  let now = 10_000;
  let watchCalls = 0;
  let libraryLoads = 0;
  let libraryVersion = "v1";

  const makeLibrary = (): Pick<Library, "people" | "unassigned" | "version"> => ({
    version: libraryVersion,
    people: [
      {
        id: "p1",
        name: "Pat",
        files: [
          {
            id: "f1",
            name: "sample.bam",
            tag: "BAM",
            size_gb: 1,
            status: "being_made",
            job: "j-stale-404",
          },
        ],
      },
    ],
    unassigned: [],
  });

  const manager = createBeingMadeWatchers({
    onProgress: () => {},
    onClearProgress: () => {},
    onRefresh: () => {
      libraryLoads += 1;
      manager.sync(makeLibrary(), { remote: false, retryStopped: false });
    },
    watch: (id, update, finished, onStoppedOrOptions) => {
      watchCalls += 1;
      return watchJob(id, update, finished, onStoppedOrOptions);
    },
    now: () => now,
    cooldownMs: 60_000,
  });
  t.after(() => manager.dispose());

  // Initial load arms the watcher once; 404 triggers onStopped -> one reconcile load -> no rearm!
  libraryLoads += 1;
  manager.sync(makeLibrary(), { remote: false, retryStopped: true });
  await timers.flush();
  assert.equal(watchCalls, 1);
  assert.equal(libraryLoads, 2);
  assert.equal(manager.activeCount(), 0);

  // Repeated background refreshes during cooldown do not rearm the unchanged stale row.
  libraryLoads += 1;
  manager.sync(makeLibrary(), { remote: false, retryStopped: false });
  await timers.flush();
  assert.equal(watchCalls, 1);

  // After cooldown elapses, a subsequent refresh retries once and cools down again.
  now += 60_000;
  libraryLoads += 1;
  manager.sync(makeLibrary(), { remote: false, retryStopped: false });
  await timers.flush();
  assert.equal(watchCalls, 2);
  assert.equal(manager.activeCount(), 0);

  // A library version change or explicit user refresh retries once cleanly.
  libraryVersion = "v2";
  libraryLoads += 1;
  manager.sync(makeLibrary(), { remote: false, retryStopped: false });
  await timers.flush();
  assert.equal(watchCalls, 3);

  libraryLoads += 1;
  manager.sync(makeLibrary(), { remote: false, retryStopped: true });
  await timers.flush();
  assert.equal(watchCalls, 4);
});

test("#2648: toolCheckKey keeps identical params/problems stable across fresh validation object references", () => {
  const first = {
    params: { input: "/data/sample.bam", threads: 4, formats: ["23andme_v5", "ancestry_v2"] },
    problems: {},
  };
  const refreshedCopy = {
    params: { formats: ["23andme_v5", "ancestry_v2"], threads: 4, input: "/data/sample.bam" },
    problems: {},
  };
  const edited = {
    params: { input: "/data/other.bam", threads: 4, formats: ["23andme_v5", "ancestry_v2"] },
    problems: {},
  };
  const withProblem = {
    params: { input: "/data/sample.bam", threads: 4, formats: ["23andme_v5", "ancestry_v2"] },
    problems: { input: "Required" },
  };

  assert.equal(formValidation.toolCheckKey(first), formValidation.toolCheckKey(refreshedCopy));
  assert.notEqual(formValidation.toolCheckKey(first), formValidation.toolCheckKey(edited));
  assert.notEqual(formValidation.toolCheckKey(first), formValidation.toolCheckKey(withProblem));
});

test("#2648: readSavedResults tolerates pruned or failing individual jobs via Promise.allSettled and throws when all fail", async (t) => {
  const { readSavedResults } = await import("../src/guided/saved-results-fetch.ts");
  const ops = new Set(["lineage/y", "lineage/mt", "ancestry/admixture"]);

  installMockEnvironment(t, (url) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-good", op: "lineage/y", status: "succeeded" },
            { id: "job-pruned", op: "lineage/mt", status: "succeeded" },
            { id: "job-503", op: "ancestry/admixture", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/v1/jobs/job-good") {
      return new Response(
        JSON.stringify({
          id: "job-good",
          op: "lineage/y",
          status: "succeeded",
          result: { metrics: { haplogroup: "R-M269" } },
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/v1/jobs/job-pruned") {
      return new Response(JSON.stringify({ id: "job-pruned", op: "lineage/mt", status: "succeeded" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response("busy", { status: 503 });
  });

  const controller = new AbortController();
  const partial = await readSavedResults("/data/sample.bam", controller.signal, ops, 5_000);
  assert.equal(partial.length, 1);
  assert.equal(partial[0]?.id, "job-good");

  // When every job fetch fails with a transport error, readSavedResults still surfaces unavailable.
  installMockEnvironment(t, (url) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-a", op: "lineage/y", status: "succeeded" },
            { id: "job-b", op: "lineage/mt", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return new Response("server down", { status: 503 });
  });

  await assert.rejects(() => readSavedResults("/data/sample.bam", controller.signal, ops, 5_000));
});

test("#2648: readSavedResults preserves body-read timeout errors while tolerating individual 404 pruned records", async (t) => {
  const { readSavedResults } = await import("../src/guided/saved-results-fetch.ts");
  const ops = new Set(["lineage/y", "lineage/mt"]);

  const stalledJsonResponse = (signal?: AbortSignal | null) =>
    new Response(
      new ReadableStream<Uint8Array>({
        start(streamController) {
          const onAbort = () => {
            streamController.error(signal?.reason ?? new DOMException("Timed out", "TimeoutError"));
          };
          if (signal?.aborted) onAbort();
          else signal?.addEventListener("abort", onAbort, { once: true });
        },
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );

  // Case 1: Every detail response returns 200 headers then stalls on body read -> must reject (unavailable + Retry).
  installMockEnvironment(t, (url, init) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-stall-1", op: "lineage/y", status: "succeeded" },
            { id: "job-stall-2", op: "lineage/mt", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return stalledJsonResponse(init?.signal);
  });

  const controller = new AbortController();
  await assert.rejects(() => readSavedResults("/data/sample.bam", controller.signal, ops, 30));

  // Case 2: One pruned 404 record + one stalled body timeout -> must reject instead of claiming ready: [].
  installMockEnvironment(t, (url, init) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-pruned-404", op: "lineage/y", status: "succeeded" },
            { id: "job-stall", op: "lineage/mt", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/v1/jobs/job-pruned-404") return new Response("not found", { status: 404 });
    return stalledJsonResponse(init?.signal);
  });

  await assert.rejects(() => readSavedResults("/data/sample.bam", controller.signal, ops, 30));

  // Case 3: Individual 404 pruned records still resolve cleanly when no transport/body error occurred.
  installMockEnvironment(t, (url) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-pruned-404", op: "lineage/y", status: "succeeded" },
            { id: "job-valid", op: "lineage/mt", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/v1/jobs/job-pruned-404") return new Response("not found", { status: 404 });
    return new Response(
      JSON.stringify({
        id: "job-valid",
        op: "lineage/mt",
        status: "succeeded",
        result: { metrics: { haplogroup: "H1" } },
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  });

  const recovered = await readSavedResults("/data/sample.bam", controller.signal, ops, 5_000);
  assert.deepEqual(
    recovered.map((entry) => entry.id),
    ["job-valid"]
  );

  // Case 4: All candidates genuinely pruned (404) -> resolves to empty array [].
  installMockEnvironment(t, (url) => {
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [{ id: "job-pruned-404", op: "lineage/y", status: "succeeded" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return new Response("not found", { status: 404 });
  });

  assert.deepEqual(await readSavedResults("/data/sample.bam", controller.signal, ops, 5_000), []);
});

test("readSavedResults always queries server-validated /v1/jobs?source= before fetching job records", async (t) => {
  const { readSavedResults } = await import("../src/guided/saved-results-fetch.ts");
  const requested: string[] = [];
  installMockEnvironment(t, (url) => {
    requested.push(url);
    if (url.startsWith("/v1/jobs?source=")) {
      return new Response(
        JSON.stringify({
          jobs: [
            { id: "job-y-ok", op: "lineage/y", status: "succeeded" },
            { id: "job-failed", op: "lineage/y", status: "failed" },
            { id: "job-other-op", op: "ancestry/admixture", status: "succeeded" },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/v1/jobs/job-y-ok") {
      return new Response(
        JSON.stringify({
          id: "job-y-ok",
          op: "lineage/y",
          status: "succeeded",
          result: { metrics: { haplogroup: "R-M269" } },
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return new Response("not found", { status: 404 });
  });

  const controller = new AbortController();
  const ops = new Set(["lineage/y", "lineage/mt"]);
  const found = await readSavedResults("/data/sample.bam", controller.signal, ops, 5_000);
  assert.deepEqual(requested, ["/v1/jobs?source=%2Fdata%2Fsample.bam", "/v1/jobs/job-y-ok"]);
  assert.equal(found.length, 1);
  assert.equal(found[0]?.id, "job-y-ok");
});

test("#2648: watchJob + createBeingMadeWatchers interleaving never emits stale progress after terminal status or removal", async (t) => {
  const timers = installControlledTimers(t);
  let handler: (path: string, init?: RequestInit) => Response | Promise<Response> = () =>
    new Response("not found", { status: 404 });
  installMockEnvironment(t, (path, init) => handler(path, init));

  const schedules = await exploreSchedules(({ hold }) => {
    timers.clearAll();
    const progressMap = new Map<string, JobUpdate>();
    let clearedCount = 0;
    let progressAfterClear = 0;
    let sseAttempt = 0;

    const makeLibrary = (present: boolean): Pick<Library, "people" | "unassigned" | "version"> => ({
      version: present ? "v1" : "v2",
      people: [
        {
          id: "p1",
          name: "Pat",
          files: present
            ? [{ id: "f1", name: "sample.bam", tag: "BAM", size_gb: 1, status: "being_made", job: "j-race" }]
            : [],
        },
      ],
      unassigned: [],
    });

    handler = async (path) => {
      if (path === "/v1/jobs/j-race/events") {
        sseAttempt += 1;
        if (sseAttempt === 1) {
          // First attempt hits 503 to trigger reconcile(false) + backoff timer.
          return new Response("busy", { status: 503 });
        }
        await hold("sse:terminal");
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(new TextEncoder().encode('id: 1\nevent: status\ndata: {"status":"succeeded"}\n\n'));
              controller.close();
            },
          }),
          { status: 200, headers: { "content-type": "text/event-stream" } }
        );
      }
      if (path === "/v1/jobs/j-race") {
        // Response headers arrive immediately; body json() resolves at a separate await boundary.
        return {
          ok: true,
          status: 200,
          json: async () => {
            await hold("reconcile:json");
            return { id: "j-race", status: "running", progress: { stage: "align", fraction: 0.4 } };
          },
        } as unknown as Response;
      }
      return new Response("not found", { status: 404 });
    };

    const manager = createBeingMadeWatchers({
      onProgress: (id, update) => {
        if (clearedCount > 0) progressAfterClear += 1;
        progressMap.set(id, update);
      },
      onClearProgress: (id) => {
        clearedCount += 1;
        progressMap.delete(id);
      },
      onRefresh: () => {},
      watch: (id, update, finished, onStoppedOrOptions) =>
        watchJob(
          id,
          update,
          finished,
          typeof onStoppedOrOptions === "function"
            ? { onStopped: onStoppedOrOptions, maxAttempts: 2 }
            : { ...onStoppedOrOptions, maxAttempts: 2 }
        ),
    });
    manager.sync(makeLibrary(true), { remote: false });

    return {
      operations: {
        reconnect: () => {
          timers.fireAll();
        },
        removeRow: () => {
          manager.sync(makeLibrary(false), { remote: false });
        },
      },
      check() {
        manager.dispose();
        assert.equal(
          progressAfterClear,
          0,
          "stale reconcile JSON must never emit progress after job finishes or clears"
        );
        assert.equal(progressMap.size, 0, "cleared job must not retain stale progress");
        assert.equal(manager.activeCount(), 0);
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2648: watchJob SSE 503 exhaustion, fallback status polling, and teardown interleave without leaks or post-stop callbacks", async (t) => {
  const timers = installControlledTimers(t);
  let handler: (path: string, init?: RequestInit) => Response | Promise<Response> = () =>
    new Response("not found", { status: 404 });
  installMockEnvironment(t, (path, init) => handler(path, init));

  const schedules = await exploreSchedules(({ hold }) => {
    timers.clearAll();
    let stopped = false;
    let callbacksAfterStop = 0;
    let finishes = 0;
    let onStoppedCalls = 0;
    let statusCalls = 0;

    handler = async (path, init) => {
      if (path === "/v1/jobs/j-fb/events") {
        await hold("sse:reply");
        return new Response("busy", { status: 503 });
      }
      if (path === "/v1/jobs/j-fb") {
        const call = ++statusCalls;
        await hold(`status:${call}`);
        if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
        if (call === 1) {
          return new Response(
            JSON.stringify({ id: "j-fb", status: "running", progress: { stage: "sort", fraction: 0.5 } }),
            { status: 200, headers: { "content-type": "application/json" } }
          );
        }
        return new Response(JSON.stringify({ id: "j-fb", status: "succeeded" }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response("not found", { status: 404 });
    };

    const stop = watchJob(
      "j-fb",
      () => {
        if (stopped) callbacksAfterStop += 1;
      },
      () => {
        if (stopped) callbacksAfterStop += 1;
        finishes += 1;
      },
      {
        maxAttempts: 0,
        pollIntervalMs: 5_000,
        onStopped: () => {
          if (stopped) callbacksAfterStop += 1;
          onStoppedCalls += 1;
        },
      }
    );

    return {
      operations: {
        firePoll: () => {
          timers.fireAll();
        },
        teardown: () => {
          stopped = true;
          stop();
        },
      },
      check() {
        assert.equal(callbacksAfterStop, 0, "no callbacks may fire after teardown");
        assert.ok(finishes <= 1, "finished may fire at most once");
        assert.equal(onStoppedCalls, 0, "running/succeeded job must not invoke onStopped");
        assert.equal(timers.pending().length, 0, "teardown must clear all pending SSE and poll timers");
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2785: streamServerEventsOnce forwards Last-Event-ID, decodes multi-line frames, ignores keepalives, and returns HTTP status on failure", async (t) => {
  const encoder = new TextEncoder();
  let seenLastEventId: string | null = null;
  let call = 0;
  installMockEnvironment(t, (_path, init) => {
    call += 1;
    seenLastEventId = new Headers(init?.headers).get("last-event-id");
    if (call === 2) {
      return new Response("gone", { status: 404 });
    }
    if (call === 3) {
      return new Response("unauthorized", { status: 401 });
    }
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            ": keepalive\n\n" + "id: 7\n" + "event: progress\n" + "data: first line\n" + "data: second line\n\n"
          )
        );
        controller.close();
      },
    });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  });

  const frames: Array<{ id?: string; event: string; data: string }> = [];
  let opened = 0;
  let healthy = 0;
  const okResult = await streamServerEventsOnce(
    "/api/next/jobs/events",
    (event, data, id) => {
      frames.push({ id, event, data });
    },
    {
      signal: new AbortController().signal,
      lastEventId: "6",
      onOpen: () => {
        opened += 1;
      },
      onHealthy: () => {
        healthy += 1;
      },
    }
  );
  assert.equal(seenLastEventId, "6");
  assert.equal(opened, 1);
  assert.ok(healthy >= 1);
  assert.equal(okResult.status, 200);
  assert.equal(okResult.lastId, "7");
  assert.deepEqual(frames, [{ id: "7", event: "progress", data: "first line\nsecond line" }]);

  const notFound = await streamServerEventsOnce("/api/next/jobs/events", () => undefined, {
    signal: new AbortController().signal,
  });
  assert.equal(notFound.status, 404);

  let unauthorizedCalls = 0;
  const unauth = await streamServerEventsOnce("/api/next/jobs/events", () => undefined, {
    signal: new AbortController().signal,
    onUnauthorized: () => {
      unauthorizedCalls += 1;
    },
  });
  assert.equal(unauth.status, 401);
  assert.equal(unauthorizedCalls, 1);
});

test("#2785: watchServerEvents preserves last accepted Last-Event-ID across read error and heartbeat timeout interrupts", async (t) => {
  const encoder = new TextEncoder();
  const seenLastIds: Array<string | null> = [];
  const received: Array<{ id?: string; data: string }> = [];
  let attempt = 0;

  installMockEnvironment(t, (_path, init) => {
    const headers = new Headers(init?.headers);
    seenLastIds.push(headers.get("last-event-id"));
    attempt += 1;

    if (attempt === 1) {
      // Stream 1 delivers accepted frames 41 and 42, starts an incomplete frame 43, then errors on read.
      let pulled = 0;
      const body = new ReadableStream<Uint8Array>({
        pull(controller) {
          pulled += 1;
          if (pulled === 1) {
            controller.enqueue(
              encoder.encode("id: 41\ndata: first\n\nid: 42\ndata: second\n\nid: 43\ndata: partial-without-end")
            );
            return;
          }
          controller.error(new Error("connection reset by peer"));
        },
      });
      return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
    }

    if (attempt === 2) {
      // Stream 2 delivers accepted frame 77, then stalls until heartbeatTimeoutMs interrupts it.
      let pulled = 0;
      const body = new ReadableStream<Uint8Array>({
        pull(controller) {
          pulled += 1;
          if (pulled === 1) {
            controller.enqueue(encoder.encode("id: 77\ndata: resumed\n\n"));
            return;
          }
          // Leave reader.read() pending so heartbeat timeout fires.
          return new Promise<void>(() => undefined);
        },
      });
      return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
    }

    // Stream 3 stops cleanly after recording its Last-Event-ID header.
    return new Response("done", { status: 410 });
  });

  let stopReason: string | undefined;
  const stopped = new Promise<void>((resolveStopped) => {
    const stop = watchServerEvents(
      "/v1/jobs/j-resume/events",
      (_event, data, id) => {
        received.push({ id, data });
      },
      () => undefined,
      {
        baseDelayMs: 5,
        maxDelayMs: 10,
        heartbeatTimeoutMs: 25,
        onStop: (reason) => {
          stopReason = reason;
          resolveStopped();
        },
      }
    );
    t.after(stop);
  });

  const deadline = new Promise<never>((_resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Server events did not stop within two seconds")), 2_000);
    t.after(() => clearTimeout(timer));
  });
  await Promise.race([stopped, deadline]);

  assert.equal(stopReason, "client_error");
  assert.deepEqual(received, [
    { id: "41", data: "first" },
    { id: "42", data: "second" },
    { id: "77", data: "resumed" },
  ]);
  assert.deepEqual(seenLastIds, [null, "42", "77"]);
});

for (const size of [255_999, 256_000, 256_001]) {
  test(`#3159: accumulated multi-line event data of ${size} characters respects stream cap`, async (t) => {
    let chunk = 0;
    let cancelled = false;
    installMockEnvironment(
      t,
      () =>
        new Response(
          new ReadableStream<Uint8Array>({
            pull(controller) {
              const text = chunk++ === 0 ? `data: ${"a".repeat(128_000)}\n` : `data: ${"b".repeat(size - 128_001)}\n\n`;
              controller.enqueue(new TextEncoder().encode(text));
            },
            cancel() {
              cancelled = true;
            },
          }),
          { headers: { "content-type": "text/event-stream" } }
        )
    );
    const controller = new AbortController();
    const frames: string[] = [];
    const result = streamServerEventsOnce(
      "/api/next/jobs/events",
      (_event, data) => {
        frames.push(data);
        controller.abort();
      },
      { signal: controller.signal }
    );
    if (size > 256_000) {
      await assert.rejects(result, /stream limit/);
      assert.deepEqual(frames, []);
    } else {
      await result;
      assert.equal(frames[0]?.length, size);
    }
    assert.equal(cancelled, true);
  });
}

test("#3159: stacked fixture installs restore the original globals", async (t) => {
  const original = [
    globalThis.fetch,
    ...["window", "document", "location"].map((key) => (globalThis as Record<string, unknown>)[key]),
  ];
  await t.test("install twice", (nested) => {
    installMockEnvironment(nested, () => new Response("first"));
    installMockEnvironment(nested, () => new Response("second"));
  });
  assert.deepEqual(
    [
      globalThis.fetch,
      ...["window", "document", "location"].map((key) => (globalThis as Record<string, unknown>)[key]),
    ],
    original
  );
});
