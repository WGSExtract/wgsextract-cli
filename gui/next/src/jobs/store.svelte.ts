import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { active, type Job, type JobsApi, type ProgressUpdate } from "./api.ts";

export function createJobsStore(api: JobsApi) {
  const jobs = new SvelteMap<string, Job>();
  const updates = new SvelteMap<string, ProgressUpdate>();
  const streams = new SvelteMap<string, AbortController>();
  const last = new SvelteMap<string, number>();
  const scope = new AbortController();
  let snapshot = $state.raw<readonly Job[]>([]);
  let loading = $state(true);
  let disconnected = $state(false);
  let updated = $state<number>();
  let pending: Promise<void> | undefined;
  let timer: ReturnType<typeof setInterval> | undefined;
  let tracking = false;

  function follow(id: string) {
    const stream = new AbortController();
    streams.set(id, stream);
    void api.follow(id, stream.signal, (event) => {
      if (event.type === "progress") {
        if (event.progress.seq !== undefined) last.set(id, event.progress.seq);
        updates.set(id, event.progress);
      } else if (event.status !== "running" && event.status !== "queued") {
        const job = jobs.get(id);
        if (job && active(job) && event.status !== "cancelling") {
          jobs.set(id, { ...job, status: event.status });
          stream.abort();
        }
        void reconcile(false);
      }
    }, last.get(id)).catch(() => {
      if (!stream.signal.aborted) {
        // The next snapshot reconciles after connection loss or a busy wait pool.
        updates.delete(id);
      }
    }).finally(() => {
      if (streams.get(id) === stream) {
        streams.delete(id);
        updates.delete(id);
      }
    });
  }

  function syncStreams() {
    const wanted = new SvelteSet((tracking ? [...jobs.values()] : []).filter((job) => job.status === "running")
      .sort((a, b) => Number(a.kind === "query") - Number(b.kind === "query"))
      .slice(0, 3).map((job) => job.id));
    for (const [id, stream] of streams) {
      if (!wanted.has(id)) {
        stream.abort();
        streams.delete(id);
        updates.delete(id);
        last.delete(id);
      }
    }
    for (const id of wanted) if (!streams.has(id)) follow(id);
  }

  function refresh(connect = false) {
    pending ??= (async () => {
      try {
        const listed = await api.list(scope.signal, connect);
        if (scope.signal.aborted) return;
        const current = new SvelteSet(listed.map((job) => job.id));
        for (const id of jobs.keys()) if (!current.has(id)) jobs.delete(id);
        for (const job of listed) jobs.set(job.id, job);
        snapshot = listed;
        for (const id of updates.keys()) if (jobs.get(id)?.status !== "running") updates.delete(id);
        for (const id of last.keys()) if (jobs.get(id)?.status !== "running") last.delete(id);
        disconnected = false;
        updated = Date.now();
        syncStreams();
      } catch {
        if (!scope.signal.aborted) disconnected = true;
      } finally {
        loading = false;
        pending = undefined;
      }
    })();
    return pending;
  }

  function reconcile(connect: boolean) {
    return pending ? pending.then(() => refresh(connect)) : refresh(connect);
  }

  return {
    jobs,
    progress: (job: Job) => updates.get(job.id) ?? job.progress,
    setTracking(value: boolean) {
      const entering = value && !tracking;
      tracking = value;
      syncStreams();
      if (entering) void reconcile(true);
    },
    get loading() { return loading; },
    get snapshot() { return snapshot; },
    get disconnected() { return disconnected; },
    get updated() { return updated; },
    refresh: () => reconcile(false),
    connect: () => reconcile(true),
    start() {
      void refresh();
      timer = setInterval(() => void refresh(), 5000);
    },
    dispose() {
      scope.abort();
      clearInterval(timer);
      for (const stream of streams.values()) stream.abort();
    },
  };
}

export type JobsStore = ReturnType<typeof createJobsStore>;
