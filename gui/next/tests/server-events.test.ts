import assert from "node:assert/strict";
import test from "node:test";
import { watchJob } from "../src/library.ts";
import { watchServerEvents } from "../src/server-events.ts";
import * as formValidation from "../src/tools/form-validation.ts";

function installMockEnvironment(
  t: test.TestContext,
  handler: (path: string, init?: RequestInit) => Response | Promise<Response>
) {
  const originalFetch = globalThis.fetch;
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalLocation = (globalThis as Record<string, unknown>).location;
  (globalThis as Record<string, unknown>).window = { __GFC_API_TOKEN__: "test-token" };
  (globalThis as Record<string, unknown>).document = { querySelector: () => null };
  (globalThis as Record<string, unknown>).location = { origin: "http://127.0.0.1:8787" };
  globalThis.fetch = (input, init) => {
    const parsed =
      input instanceof URL ? input : new URL(typeof input === "string" ? input : input.url, "http://127.0.0.1:8787");
    return Promise.resolve(handler(`${parsed.pathname}${parsed.search}`, init));
  };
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

test("#2648: toolCheckKey keeps identical params/problems stable across fresh validation object references", () => {
  assert.equal(typeof formValidation.toolCheckKey, "function");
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
