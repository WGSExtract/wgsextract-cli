import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { compileModule } from "svelte/compiler";
import {
  createJobsApi,
  decodeGlobalFrame,
  groupJobs,
  JobRequestError,
  type GlobalStreamUpdate,
  type Job,
  type JobsApi,
} from "../src/jobs/api.ts";
import { jobTimestamp } from "../src/jobs/format.ts";
import { STREAM_RETRY_BASE_MS } from "../src/jobs/polling.ts";
import type * as JobsStoreModule from "../src/jobs/store.svelte.ts";

const SVELTE_MODULE_HOOK_KEY = Symbol.for("wgse.gui.next.svelteModuleTestHook");

async function loadCompiledJobsStore(): Promise<typeof JobsStoreModule> {
  const globalRecord = globalThis as Record<PropertyKey, unknown>;
  if (!globalRecord[SVELTE_MODULE_HOOK_KEY]) {
    globalRecord[SVELTE_MODULE_HOOK_KEY] = true;
    registerHooks({
      load(url, context, nextLoad) {
        if (url.endsWith(".svelte.ts")) {
          const filename = fileURLToPath(url);
          const source = readFileSync(filename, "utf8");
          const stripped = stripTypeScriptTypes(source);
          const compiled = compileModule(stripped, { filename, generate: "client" });
          return { format: "module", source: compiled.js.code, shortCircuit: true };
        }
        return nextLoad(url, context);
      },
    });
  }
  return await import("../src/jobs/store.svelte.ts");
}

function makeFakeApi(overrides: Partial<JobsApi> = {}): JobsApi {
  return {
    list: () => Promise.resolve([]),
    lastListComplete: () => true,
    lastListUnchanged: () => false,
    get: (id) =>
      Promise.resolve({
        id,
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-16T00:00:00Z",
      }),
    coverage: () => Promise.reject(new Error("unused")),
    relatedness: () => Promise.reject(new Error("unused")),
    sharedDna: () => Promise.reject(new Error("unused")),
    outputs: () => Promise.reject(new Error("unused")),
    provenance: () => Promise.resolve(null),
    reveal: () => Promise.resolve(),
    reuseSource: () => Promise.reject(new Error("unused")),
    checkAlternate: () => Promise.reject(new Error("unused")),
    startAlternate: () => Promise.reject(new Error("unused")),
    log: () => Promise.resolve({ text: "", truncated: false }),
    cancel: () => Promise.reject(new Error("unused")),
    removeHistoryEntry: () => Promise.resolve({ removed: [] }),
    removeHistoryEntries: () => Promise.resolve({ removed: [] }),
    rerun: () => Promise.reject(new Error("unused")),
    followGlobal: () => Promise.resolve({ unsupported: true }),
    follow: () => Promise.resolve(),
    ...overrides,
  };
}

function installFakeTimers(t: test.TestContext) {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const scheduled = new Map<number, { fn: () => void; delay: number }>();
  let nextId = 1;

  globalThis.setTimeout = ((callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]) => {
    const id = nextId++;
    scheduled.set(id, { fn: () => callback(...args), delay: Number(delay ?? 0) });
    return id as unknown as ReturnType<typeof setTimeout>;
  }) as typeof setTimeout;

  globalThis.clearTimeout = ((id?: ReturnType<typeof setTimeout>) => {
    if (typeof id === "number") scheduled.delete(id);
  }) as typeof clearTimeout;

  t.after(() => {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  });

  return {
    entries: () => [...scheduled.entries()].map(([id, entry]) => ({ id, delay: entry.delay })),
    fireByDelay(delay: number) {
      let fired = false;
      for (const [id, entry] of [...scheduled.entries()]) {
        if (entry.delay === delay) {
          scheduled.delete(id);
          entry.fn();
          fired = true;
        }
      }
      return fired;
    },
    fireAll() {
      const items = [...scheduled.entries()];
      scheduled.clear();
      for (const [, entry] of items) entry.fn();
    },
    flushMicrotasks: async () => {
      for (let i = 0; i < 10; i += 1) {
        await Promise.resolve();
      }
    },
  };
}

test("#2785: compiled Svelte jobs store marks global SSE healthy, cleans up on disconnect, and reconnects", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);

  type StreamAttempt = {
    signal: AbortSignal;
    update: (event: GlobalStreamUpdate) => void;
    onOpen?: () => void;
    resolve: (result: { unsupported?: boolean }) => void;
    reject: (error: Error) => void;
  };
  const attempts: StreamAttempt[] = [];
  const api = makeFakeApi({
    followGlobal(signal, update, onOpen) {
      return new Promise<{ unsupported?: boolean }>((resolve, reject) => {
        attempts.push({ signal, update, onOpen, resolve, reject });
      });
    },
  });

  const store = createJobsStore(api);
  t.after(() => store.dispose());

  store.start();
  await timers.flushMicrotasks();

  assert.equal(attempts.length, 1, "start() must open the global SSE stream");
  assert.equal(store.globalStreamHealthy, false);

  const firstAttempt = attempts[0];
  assert.ok(firstAttempt, "expected first global SSE attempt");
  // Calling onOpen/markHealthy MUST transition globalStreamHealthy to true even under Svelte 5 $state runtime.
  firstAttempt.onOpen?.();
  assert.equal(store.globalStreamHealthy, true, "markHealthy() must succeed against the real Svelte 5 runtime");

  // Simulate an unexpected disconnect (network error).
  firstAttempt.reject(new Error("stream reset"));
  await timers.flushMicrotasks();
  assert.equal(store.globalStreamHealthy, false, "disconnect must clean up globalStream health");

  // Reconnect timer (STREAM_RETRY_BASE_MS) must open a second global SSE stream.
  assert.equal(timers.fireByDelay(STREAM_RETRY_BASE_MS), true, "disconnect must schedule global SSE reconnect backoff");
  await timers.flushMicrotasks();
  assert.equal(attempts.length, 2, "global SSE must reconnect after disconnect cleanup");

  // Second stream becomes healthy too.
  const secondAttempt = attempts[1];
  assert.ok(secondAttempt, "expected second global SSE attempt");
  secondAttempt.onOpen?.();
  assert.equal(store.globalStreamHealthy, true, "reconnected global SSE must become healthy again");
});

for (const eventTime of ["2026-12-31T12:00:00+00:00", undefined, "invalid-time"]) {
  test(`jobs store uses decoded finish time before a held list resolves (${eventTime ?? "missing"})`, async (t) => {
    const { createJobsStore } = await loadCompiledJobsStore();
    const timers = installFakeTimers(t);
    const running: Job = {
      id: "old-running",
      op: "qc/coverage",
      status: "running",
      created: "2026-12-31T08:00:00+00:00",
      started: "2026-12-31T09:00:00+00:00",
    };
    const recent: Job[] = Array.from({ length: 5 }, (_, index) => ({
      id: `recent-${index}`,
      op: running.op,
      status: "succeeded",
      created: `2026-12-31T10:0${index}:00+00:00`,
      finished: "2026-12-31T11:00:00+00:00",
    }));
    let listed = [running, ...recent];
    let listCalls = 0;
    let finishList: ((jobs: Job[]) => void) | undefined;
    let pushGlobal: ((event: GlobalStreamUpdate) => void) | undefined;
    let openGlobal: (() => void) | undefined;
    const store = createJobsStore(
      makeFakeApi({
        list() {
          listCalls += 1;
          if (listCalls === 2) {
            return new Promise<Job[]>((resolve) => {
              finishList = resolve;
            });
          }
          return Promise.resolve(listed);
        },
        followGlobal(_signal, update, onOpen) {
          pushGlobal = update;
          openGlobal = onOpen;
          return new Promise<{ unsupported?: boolean }>(() => undefined);
        },
      })
    );
    t.after(() => store.dispose());
    store.start();
    await timers.flushMicrotasks();
    assert.ok(openGlobal);
    openGlobal();
    assert.ok(finishList, "hold the stream-open reconciliation until after completion");
    assert.ok(pushGlobal);
    const tiedHistory = groupJobs([...store.snapshot]).history.map((job) => job.id);
    const decoded = decodeGlobalFrame(
      "status",
      JSON.stringify({ job_id: running.id, status: "succeeded", time: eventTime })
    );
    assert.ok(decoded);
    pushGlobal(decoded);

    const finished = store.jobs.get(running.id);
    assert.ok(finished);
    assert.equal(finished.status, "succeeded");
    const validTime = eventTime !== undefined && Number.isFinite(Date.parse(eventTime));
    assert.equal(finished.finished, validTime ? eventTime : undefined, "preserve the daemon finish timestamp");
    assert.equal(jobTimestamp(finished), validTime ? eventTime : running.started);
    const history = groupJobs([...store.snapshot]).history.map((job) => job.id);
    assert.deepEqual(history, validTime ? [running.id, ...tiedHistory] : [...tiedHistory, running.id]);
    if (validTime) assert.equal(history.slice(0, 5)[0], running.id, "newly finished job leads the preview immediately");

    // The authoritative list still wins; an old replay must not replace its timestamp.
    const savedFinished = "2026-12-31T12:00:01+00:00";
    listed = [{ ...running, status: "succeeded", finished: savedFinished }, ...recent];
    finishList(listed);
    await store.refresh();
    assert.equal(store.jobs.get(running.id)?.finished, savedFinished);
    assert.deepEqual(
      groupJobs([...store.snapshot]).history.map((job) => job.id),
      [running.id, ...tiedHistory]
    );
    const callsBeforeReplay = listCalls;
    pushGlobal(decoded);
    await timers.flushMicrotasks();
    assert.equal(store.jobs.get(running.id)?.finished, savedFinished);
    assert.equal(listCalls, callsBeforeReplay, "replaying the finished status does not request another list");
    assert.deepEqual(timers.entries(), [], "healthy global stream still replaces polling");
  });
}

test("#2785: a global SSE removal drops a job another window removed without restarting polling", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);

  const finishedJob: Job = {
    id: "j-removed-elsewhere",
    op: "qc/coverage",
    status: "succeeded",
    created: "2026-12-16T00:00:00Z",
  };
  let listed: Job[] = [finishedJob];
  let listCalls = 0;
  let pushGlobal: ((event: GlobalStreamUpdate) => void) | undefined;
  let openGlobal: (() => void) | undefined;
  const api = makeFakeApi({
    list() {
      listCalls += 1;
      return Promise.resolve(listed);
    },
    followGlobal(_signal, update, onOpen) {
      pushGlobal = update;
      openGlobal = onOpen;
      return new Promise<{ unsupported?: boolean }>(() => undefined);
    },
  });

  const store = createJobsStore(api);
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();
  openGlobal?.();
  await timers.flushMicrotasks();
  assert.equal(store.globalStreamHealthy, true);
  assert.deepEqual(
    store.snapshot.map((job) => job.id),
    [finishedJob.id]
  );
  assert.deepEqual(timers.entries(), [], "a healthy global stream replaces list polling");

  const callsBeforeUnknownRemoval = listCalls;
  pushGlobal?.({ type: "removed", jobId: "j-never-listed" });
  await timers.flushMicrotasks();
  assert.equal(listCalls, callsBeforeUnknownRemoval, "removing a job this window never listed needs no reconcile");

  listed = [];
  const callsBeforeRemoval = listCalls;
  pushGlobal?.({ type: "removed", jobId: finishedJob.id });
  await timers.flushMicrotasks();

  assert.equal(listCalls, callsBeforeRemoval + 1, "a removal event reconciles the job list once");
  assert.deepEqual(store.snapshot, [], "the removed job leaves the window");
});

test("jobs store reconciles a removal for an unseen job in an in-flight snapshot", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const removedJob: Job = {
    id: "removed-during-list",
    op: "qc/coverage",
    status: "succeeded",
    created: "2026-12-16T00:00:00Z",
  };
  let listCalls = 0;
  let finishSnapshot: ((jobs: Job[]) => void) | undefined;
  let pushGlobal: ((event: GlobalStreamUpdate) => void) | undefined;
  let openGlobal: (() => void) | undefined;
  const store = createJobsStore(
    makeFakeApi({
      list() {
        listCalls += 1;
        if (listCalls === 2) {
          return new Promise<Job[]>((resolve) => {
            finishSnapshot = resolve;
          });
        }
        return Promise.resolve([]);
      },
      followGlobal(_signal, update, onOpen) {
        pushGlobal = update;
        openGlobal = onOpen;
        return new Promise<{ unsupported?: boolean }>(() => undefined);
      },
    })
  );
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();
  openGlobal?.();
  await timers.flushMicrotasks();
  assert.equal(store.globalStreamHealthy, true);
  assert.equal(listCalls, 2, "opening the stream starts a reconciliation snapshot");
  assert.equal(store.jobs.has(removedJob.id), false);
  assert.ok(finishSnapshot);
  assert.ok(pushGlobal);

  // The server captured this newly finished job before another window removed it.
  // Its list response arrives after the removal event, so the local map is still empty.
  pushGlobal({ type: "removed", jobId: removedJob.id });
  finishSnapshot([removedJob]);
  await timers.flushMicrotasks();

  assert.deepEqual(store.snapshot, [], "a late snapshot must not leave the removed job listed");
  assert.equal(store.jobs.has(removedJob.id), false);
  assert.equal(listCalls, 3, "reconcile once after the in-flight snapshot settles");
  assert.deepEqual(timers.entries(), [], "the healthy stream must still replace periodic list polling");
});

test("jobs store clears a removed job when a connect snapshot is followed by a cached plain 304", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const removedJob: Job = {
    id: "removed-during-connect",
    op: "qc/coverage",
    status: "succeeded",
    created: "2026-12-31",
  };
  let finishConnect: ((response: Response) => void) | undefined;
  const connectResponse = new Promise<Response>((resolve) => {
    finishConnect = resolve;
  });
  const requests: string[] = [];
  t.mock.method(globalThis, "fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : input, "http://localhost");
    requests.push(url.search);
    if (url.searchParams.get("connect") === "1") return connectResponse;
    const etag = new Headers(init?.headers).get("if-none-match");
    if (etag) {
      assert.equal(etag, '"empty"');
      return Promise.resolve(new Response(null, { status: 304 }));
    }
    return Promise.resolve(Response.json({ jobs: [], complete: true }, { headers: { etag: '"empty"' } }));
  });
  const api = createJobsApi(false, () => "tok");
  let pushGlobal: ((event: GlobalStreamUpdate) => void) | undefined;
  let openGlobal: (() => void) | undefined;
  t.mock.method(api, "followGlobal", (_signal: AbortSignal, update: typeof pushGlobal, onOpen: typeof openGlobal) => {
    pushGlobal = update;
    openGlobal = onOpen;
    return new Promise<{ unsupported?: boolean }>(() => undefined);
  });
  const store = createJobsStore(api);
  t.after(() => store.dispose());
  store.start();
  await store.refresh();
  assert.ok(openGlobal);
  openGlobal();
  await store.refresh();
  assert.equal(store.globalStreamHealthy, true);
  assert.deepEqual(store.snapshot, []);

  const connecting = store.connect();
  assert.equal(requests.at(-1), "?detail=1&connect=1");
  assert.ok(pushGlobal);
  assert.ok(finishConnect);
  pushGlobal({ type: "removed", jobId: removedJob.id });
  finishConnect(Response.json({ jobs: [removedJob], complete: true }, { headers: { etag: '"with-job"' } }));
  await connecting;
  // Drain the queued plain reconciliation, including a repeated same-URL 304.
  await store.refresh();

  assert.equal(requests.at(-1), "?detail=1");
  assert.deepEqual(store.snapshot, [], "the plain cache must replace the stale connect snapshot");
  assert.equal(store.jobs.has(removedJob.id), false);
  assert.equal(api.lastListUnchanged(), true, "the repeated plain 304 keeps the optimization");
  assert.deepEqual(timers.entries(), [], "healthy SSE still replaces periodic list polling");
});

test("#2785: each global stream connection reconciles once, even when it replays finished jobs", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const finished = (["succeeded", "failed", "cancelled"] as const).map((status, index) => ({
    id: `done-${index}`,
    op: "qc/coverage",
    status,
    created: "2026-12-26T00:00:00Z",
  }));
  type StreamAttempt = {
    update: (event: GlobalStreamUpdate) => void;
    onOpen?: () => void;
    reject: (error: Error) => void;
  };
  const attempts: StreamAttempt[] = [];
  const server = { jobs: [...finished, { ...finished[0], id: "removed" } as Job], lists: 0 };
  const store = createJobsStore(
    makeFakeApi({
      list: () => {
        server.lists += 1;
        return Promise.resolve([...server.jobs]);
      },
      followGlobal: (_signal, update, onOpen) =>
        new Promise((_resolve, reject) => {
          attempts.push({ update, onOpen, reject });
        }),
    })
  );
  t.after(() => store.dispose());

  store.start();
  await timers.flushMicrotasks();
  assert.equal(store.jobs.has("removed"), true);

  // Removed after the snapshot was read but before the stream subscribed, so no event reports it.
  server.jobs = finished;
  attempts[0]?.onOpen?.();
  await timers.flushMicrotasks();
  assert.equal(store.jobs.has("removed"), false, "a removal missed between the snapshot and the stream must clear");

  attempts[0]?.reject(new Error("stream reset"));
  await timers.flushMicrotasks();
  assert.equal(timers.fireByDelay(STREAM_RETRY_BASE_MS), true);
  await timers.flushMicrotasks();
  const listsBeforeReconnect = server.lists;
  attempts[1]?.onOpen?.();
  for (const { id, status } of finished) {
    attempts[1]?.update({ type: "status", jobId: id, status });
    await timers.flushMicrotasks();
  }
  assert.equal(server.lists - listsBeforeReconnect, 1, "replaying finished jobs must not list again for each one");
});

test("#2785: waitForJob retries transient final fetch failures with bounded backoff and rejects persistent/4xx errors", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);

  const terminalJob: Job = {
    id: "j-transient",
    op: "qc/coverage",
    status: "succeeded",
    created: "2026-12-16T00:00:00Z",
    result: { metrics: { mean: 30 } },
  };
  let transientCalls = 0;
  let persistentCalls = 0;
  let notFoundCalls = 0;

  const api = makeFakeApi({
    list: () =>
      Promise.resolve([
        { id: "j-transient", op: "qc/coverage", status: "succeeded", created: "2026-12-16T00:00:00Z" },
        { id: "j-fail", op: "qc/coverage", status: "failed", created: "2026-12-16T00:00:00Z" },
        { id: "j-404", op: "qc/coverage", status: "succeeded", created: "2026-12-16T00:00:00Z" },
      ]),
    get(id) {
      if (id === "j-transient") {
        transientCalls += 1;
        if (transientCalls <= 2) return Promise.reject(new Error("temporary network glitch"));
        return Promise.resolve(terminalJob);
      }
      if (id === "j-fail") {
        persistentCalls += 1;
        return Promise.reject(new JobRequestError(503, "busy", undefined, "server unavailable"));
      }
      notFoundCalls += 1;
      return Promise.reject(new JobRequestError(404, "not_found", undefined, "gone"));
    },
  });

  const store = createJobsStore(api);
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();

  // Case 1: Already-terminal job recovers after 2 transient fetchFinal failures.
  const transientPromise = store.waitForJob("j-transient", new AbortController().signal);
  await timers.flushMicrotasks();
  assert.equal(transientCalls, 1);
  assert.equal(timers.fireByDelay(250), true, "first retry scheduled at 250ms");
  await timers.flushMicrotasks();
  assert.equal(transientCalls, 2);
  assert.equal(timers.fireByDelay(500), true, "second retry scheduled at 500ms");
  await timers.flushMicrotasks();
  const resolved = await transientPromise;
  assert.equal(transientCalls, 3);
  assert.equal(resolved.id, "j-transient");

  // Case 2: Persistent 503 rejects explicitly after bounded retries instead of hanging for 120s.
  const persistentPromise = store.waitForJob("j-fail", new AbortController().signal);
  persistentPromise.catch(() => undefined);
  await timers.flushMicrotasks();
  assert.equal(timers.fireByDelay(250), true);
  await timers.flushMicrotasks();
  assert.equal(timers.fireByDelay(500), true);
  await timers.flushMicrotasks();
  assert.equal(timers.fireByDelay(1_000), true);
  await timers.flushMicrotasks();
  await assert.rejects(persistentPromise, /server unavailable/);
  assert.equal(persistentCalls, 4);

  // Case 3: Non-retryable 404 rejects immediately without waiting for backoff retries.
  const notFoundPromise = store.waitForJob("j-404", new AbortController().signal);
  await assert.rejects(notFoundPromise, /gone/);
  assert.equal(notFoundCalls, 1);
});

test("#2785: disposing the jobs store aborts and settles all pending waitForJob promises", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);

  let getSignalAborted = false;
  const api = makeFakeApi({
    list: () =>
      Promise.resolve([
        { id: "j-running", op: "qc/coverage", status: "running", created: "2026-12-16T00:00:00Z" },
        { id: "j-terminal", op: "qc/coverage", status: "succeeded", created: "2026-12-16T00:00:00Z" },
      ]),
    get(_id, signal) {
      return new Promise<Job>((_resolve, reject) => {
        signal.addEventListener("abort", () => {
          getSignalAborted = true;
          reject(new DOMException("Aborted", "AbortError"));
        });
      });
    },
  });

  const store = createJobsStore(api);
  store.start();
  await timers.flushMicrotasks();

  const waitingRunning = store.waitForJob("j-running", new AbortController().signal);
  const waitingInFlight = store.waitForJob("j-terminal", new AbortController().signal);
  waitingRunning.catch(() => undefined);
  waitingInFlight.catch(() => undefined);
  await timers.flushMicrotasks();

  store.dispose();
  await assert.rejects(waitingRunning, { name: "AbortError" });
  await assert.rejects(waitingInFlight, { name: "AbortError" });
  assert.equal(getSignalAborted, true, "disposal must abort in-flight api.get requests");

  // Calling waitForJob after disposal rejects immediately instead of hanging.
  await assert.rejects(store.waitForJob("j-running", new AbortController().signal), { name: "AbortError" });
});

test("#2785: shared watchers receive global progress and completion without per-job streams", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const listed: Job[] = ["first", "second"].map((id) => ({
    id,
    op: "reads/align",
    status: "running",
    created: "2026-01-01T00:00:00Z",
  }));
  let push: ((event: GlobalStreamUpdate) => void) | undefined;
  let perJobStreams = 0;
  const store = createJobsStore(
    makeFakeApi({
      list: () => Promise.resolve(listed),
      followGlobal(_signal, update, onOpen) {
        push = update;
        onOpen?.();
        return new Promise(() => {});
      },
      follow() {
        perJobStreams += 1;
        return Promise.resolve();
      },
    })
  );
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();
  const progress: number[] = [];
  const completed: string[] = [];
  const stopFirst = store.watchJob(
    "first",
    (value) => progress.push(value.fraction ?? -1),
    (status) => completed.push(`first:${status}`)
  );
  store.watchJob(
    "second",
    () => {},
    (status) => completed.push(`second:${status}`)
  );
  store.setTracking(true);
  assert.ok(push);
  push({ type: "progress", jobId: "first", progress: { fraction: 0.5, seq: 1 } });
  push({ type: "status", jobId: "second", status: "failed" });
  stopFirst();
  push({ type: "status", jobId: "first", status: "succeeded" });
  push({ type: "status", jobId: "second", status: "failed" });
  await timers.flushMicrotasks();
  assert.deepEqual(progress, [0.5]);
  assert.deepEqual(completed, ["second:failed"]);
  assert.equal(perJobStreams, 0);
  assert.equal(store.globalStreamHealthy, true);
});

test("#2785: watchJob stops vanished jobs after one targeted 4xx lookup while the global stream is healthy", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const lookedUp: string[] = [];
  const stopped: string[] = [];
  const finished: string[] = [];
  const store = createJobsStore(
    makeFakeApi({
      get(id) {
        lookedUp.push(id);
        return Promise.reject(new JobRequestError(id === "gone" ? 410 : 404, "not_found", undefined, "gone"));
      },
      followGlobal(_signal, _update, onOpen) {
        onOpen?.();
        return new Promise(() => {});
      },
    })
  );
  t.after(() => store.dispose());
  // One watcher starts before the first complete snapshot, the other after it.
  store.watchJob(
    "missing",
    () => {},
    (status) => finished.push(status),
    () => stopped.push("missing")
  );
  store.start();
  await timers.flushMicrotasks();
  store.watchJob(
    "gone",
    () => {},
    (status) => finished.push(status),
    () => stopped.push("gone")
  );
  await timers.flushMicrotasks();
  assert.equal(store.globalStreamHealthy, true);
  assert.deepEqual(timers.entries(), [], "no list poll will arrive to rescue a missing watcher");
  assert.deepEqual(lookedUp, ["missing", "gone"]);
  assert.deepEqual(stopped, ["missing", "gone"]);
  assert.deepEqual(finished, []);
  await store.refresh();
  assert.deepEqual(lookedUp, ["missing", "gone"], "stopped watchers must not look up the job again");
  assert.deepEqual(stopped, ["missing", "gone"], "onStopped must run once");
});

test("#2785: watchJob retries transient failures on a timer and stops after a 4xx", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  let complete = false;
  let lookups = 0;
  let stops = 0;
  const finished: string[] = [];
  const store = createJobsStore(
    makeFakeApi({
      lastListComplete: () => complete,
      get() {
        lookups += 1;
        return Promise.reject(
          lookups === 1
            ? new JobRequestError(503, "busy", undefined, "unavailable")
            : new JobRequestError(404, "not_found", undefined, "gone")
        );
      },
      followGlobal(_signal, _update, onOpen) {
        onOpen?.();
        return new Promise(() => {});
      },
    })
  );
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();
  store.watchJob(
    "not-listed",
    () => {},
    (status) => finished.push(status),
    () => {
      stops += 1;
    }
  );
  await timers.flushMicrotasks();
  assert.equal(lookups, 0, "a partial list cannot establish that a job is missing");
  complete = true;
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 1, "one snapshot makes only one targeted lookup, even after a server failure");
  assert.equal(stops, 0, "server failures do not mean the job vanished");
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 1, "fresh snapshots must not bypass the retry backoff");
  assert.equal(timers.fireByDelay(250), true);
  await timers.flushMicrotasks();
  assert.equal(lookups, 2, "the retry timer performs the targeted lookup");
  assert.equal(stops, 1, "a later 4xx stops the watcher");
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 2, "stopped watchers do not check again");
  assert.equal(stops, 1, "onStopped runs only once");
  assert.deepEqual(finished, [], "a vanished job does not report a terminal status");
});

test("#2785: watchJob checks again after a missing job reappears in a snapshot", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const job: Job = {
    id: "reappearing",
    op: "qc/coverage",
    status: "running",
    created: "2026-12-16T00:00:00Z",
  };
  let listed: Job[] = [];
  let lookups = 0;
  let stops = 0;
  const store = createJobsStore(
    makeFakeApi({
      list: () => Promise.resolve(listed),
      get() {
        lookups += 1;
        return lookups === 1
          ? Promise.resolve(job)
          : Promise.reject(new JobRequestError(410, "not_found", undefined, "gone"));
      },
    })
  );
  t.after(() => store.dispose());
  await store.refresh();
  store.watchJob(
    job.id,
    () => {},
    () => {},
    () => {
      stops += 1;
    }
  );
  await timers.flushMicrotasks();
  assert.equal(lookups, 1);
  await store.refresh();
  assert.equal(lookups, 1, "a successful lookup is not repeated while the job remains absent");
  listed = [job];
  await store.refresh();
  assert.equal(lookups, 1, "a listed job needs no targeted lookup");
  listed = [];
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 2, "a listed snapshot resets the vanished-job check");
  assert.equal(stops, 1);
});

test("#2785: watchJob ignores a vanished-job lookup after unsubscribe", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  let rejectLookup: ((error: Error) => void) | undefined;
  let stops = 0;
  const store = createJobsStore(
    makeFakeApi({
      get: () =>
        new Promise((_resolve, reject) => {
          rejectLookup = reject;
        }),
    })
  );
  t.after(() => store.dispose());
  await store.refresh();
  const unsubscribe = store.watchJob(
    "missing",
    () => {},
    () => {},
    () => {
      stops += 1;
    }
  );
  unsubscribe();
  assert.ok(rejectLookup);
  rejectLookup(new JobRequestError(404, "not_found", undefined, "gone"));
  await timers.flushMicrotasks();
  assert.equal(stops, 0, "unsubscribed watchers must not reload their caller");
});

for (const failure of [408, 429, 503, "network"] as const) {
  test(`#2785: watchJob retries ${failure} without list polling or stopping`, async (t) => {
    const { createJobsStore } = await loadCompiledJobsStore();
    const timers = installFakeTimers(t);
    let lookups = 0;
    let stops = 0;
    const finished: string[] = [];
    const store = createJobsStore(
      makeFakeApi({
        get(id) {
          lookups += 1;
          if (lookups === 1)
            return Promise.reject(
              failure === "network" ? new Error("offline") : new JobRequestError(failure, "busy", undefined, "retry")
            );
          return Promise.resolve({ id, op: "qc/coverage", status: "succeeded", created: "2026-12-16T00:00:00Z" });
        },
        followGlobal(_signal, _update, onOpen) {
          onOpen?.();
          return new Promise(() => {});
        },
      })
    );
    t.after(() => store.dispose());
    store.start();
    await timers.flushMicrotasks();
    store.watchJob(
      "missing",
      () => {},
      (status) => finished.push(status),
      () => {
        stops += 1;
      }
    );
    await timers.flushMicrotasks();
    assert.equal(store.globalStreamHealthy, true);
    assert.equal(stops, 0);
    assert.equal(lookups, 1);
    assert.deepEqual(
      timers.entries().map(({ delay }) => delay),
      [250],
      "only the targeted retry is scheduled"
    );
    assert.equal(timers.fireByDelay(250), true);
    await timers.flushMicrotasks();
    assert.equal(lookups, 2);
    assert.equal(stops, 0);
    assert.deepEqual(finished, ["succeeded"]);
    assert.deepEqual(timers.entries(), [], "completion cancels retry timers");
  });
}

test("#2785: watchJob caps transient retries and checks again on the next complete snapshot", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  let lookups = 0;
  let stops = 0;
  const store = createJobsStore(
    makeFakeApi({
      get() {
        lookups += 1;
        return Promise.reject(
          lookups <= 6 ? new Error("offline") : new JobRequestError(404, "not_found", undefined, "gone")
        );
      },
    })
  );
  t.after(() => store.dispose());
  await store.refresh();
  store.watchJob(
    "missing",
    () => {},
    () => {},
    () => {
      stops += 1;
    }
  );
  await timers.flushMicrotasks();
  for (const delay of [250, 500, 1_000, 2_000, 2_000]) {
    await store.refresh();
    await timers.flushMicrotasks();
    assert.deepEqual(
      timers.entries().map((entry) => entry.delay),
      [delay]
    );
    assert.equal(timers.fireByDelay(delay), true);
    await timers.flushMicrotasks();
  }
  assert.equal(lookups, 6, "initial lookup plus five retries");
  assert.equal(stops, 0, "transient failure never means the job vanished");
  assert.deepEqual(timers.entries(), []);
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 7, "the next complete snapshot starts exactly one lookup after the retry cap");
  assert.equal(stops, 1, "a recovered daemon's 404 stops the watcher");
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 7, "stopped watchers do not check again");
  assert.equal(stops, 1, "onStopped runs only once");
  assert.deepEqual(timers.entries(), []);
});

test("#2785: watchJob pauses missing-job retries while hidden and resumes when visible", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const document = Object.assign(new EventTarget(), { hidden: false });
  Object.defineProperty(globalThis, "document", { configurable: true, value: document });
  t.after(() => {
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
  });
  let lookups = 0;
  const store = createJobsStore(
    makeFakeApi({
      get() {
        lookups += 1;
        return Promise.reject(new Error("offline"));
      },
    })
  );
  t.after(() => store.dispose());
  await store.refresh();
  const unsubscribe = store.watchJob(
    "missing",
    () => {},
    () => {}
  );
  await timers.flushMicrotasks();
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.deepEqual(timers.entries(), []);
  timers.fireAll();
  await store.refresh();
  await timers.flushMicrotasks();
  assert.equal(lookups, 1);
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(timers.fireByDelay(250), true);
  await timers.flushMicrotasks();
  assert.equal(lookups, 2);
  unsubscribe();
  document.dispatchEvent(new Event("visibilitychange"));
  assert.deepEqual(timers.entries(), [], "unsubscribe removes timer and visibility listener");
});

test("#2785: watchJob cancels the visibility retry when a focus snapshot starts a lookup", async (t) => {
  const { createJobsStore } = await loadCompiledJobsStore();
  const timers = installFakeTimers(t);
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const document = Object.assign(new EventTarget(), { hidden: true });
  Object.defineProperty(globalThis, "document", { configurable: true, value: document });
  t.after(() => {
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
  });
  let lookups = 0;
  let stops = 0;
  let rejectLookup: ((error: Error) => void) | undefined;
  const store = createJobsStore(
    makeFakeApi({
      get() {
        lookups += 1;
        return new Promise((_resolve, reject) => {
          rejectLookup = reject;
        });
      },
      followGlobal(_signal, _update, onOpen) {
        onOpen?.();
        return new Promise(() => {});
      },
    })
  );
  t.after(() => store.dispose());
  store.start();
  await timers.flushMicrotasks();
  store.watchJob(
    "missing",
    () => {},
    () => {},
    () => {
      stops += 1;
    }
  );
  assert.equal(lookups, 0, "hidden watchers defer their initial lookup");
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.deepEqual(
    timers
      .entries()
      .map(({ delay }) => delay)
      .sort((a, b) => a - b),
    [100, 250],
    "becoming visible schedules the store's focus refresh and the watcher's retry"
  );
  assert.equal(timers.fireByDelay(100), true);
  await timers.flushMicrotasks();
  assert.equal(lookups, 1, "the focus snapshot starts the lookup");
  assert.equal(timers.fireByDelay(250), false, "the focus lookup cancels the pending visibility retry");
  await timers.flushMicrotasks();
  assert.equal(lookups, 1, "no second lookup starts while the first is in flight");
  assert.ok(rejectLookup);
  rejectLookup(new JobRequestError(404, "not_found", undefined, "gone"));
  await timers.flushMicrotasks();
  assert.equal(stops, 1);
  assert.deepEqual(timers.entries(), []);
});

for (const action of ["unsubscribe", "completion", "dispose"] as const) {
  test(`#2785: watchJob cancels a pending transient retry on ${action}`, async (t) => {
    const { createJobsStore } = await loadCompiledJobsStore();
    const timers = installFakeTimers(t);
    let lookups = 0;
    let pushGlobal: ((event: GlobalStreamUpdate) => void) | undefined;
    const finished: string[] = [];
    const store = createJobsStore(
      makeFakeApi({
        get() {
          lookups += 1;
          return Promise.reject(new Error("offline"));
        },
        followGlobal(_signal, update, onOpen) {
          pushGlobal = update;
          onOpen?.();
          return new Promise(() => {});
        },
      })
    );
    t.after(() => store.dispose());
    store.start();
    await timers.flushMicrotasks();
    const unsubscribe = store.watchJob(
      "missing",
      () => {},
      (status) => finished.push(status)
    );
    await timers.flushMicrotasks();
    assert.deepEqual(
      timers.entries().map(({ delay }) => delay),
      [250]
    );
    if (action === "unsubscribe") unsubscribe();
    else if (action === "dispose") store.dispose();
    else {
      assert.ok(pushGlobal);
      pushGlobal({ type: "status", jobId: "missing", status: "succeeded" });
    }
    await timers.flushMicrotasks();
    assert.deepEqual(timers.entries(), []);
    timers.fireAll();
    await timers.flushMicrotasks();
    assert.equal(lookups, 1);
    assert.deepEqual(finished, action === "completion" ? ["succeeded"] : []);
  });
}
