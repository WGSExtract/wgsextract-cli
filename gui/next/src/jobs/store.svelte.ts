import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { active, type Job, type JobsApi, type ProgressUpdate } from "./api.ts";
import { rememberStep, type Step } from "./details.ts";

export interface AlternateAttempt {
  id: string;
  folder: string;
  status: "sending" | "finding" | "pending" | "resend" | "refused" | "accepted";
  error?: string;
  errorCode?: string;
  collapsed?: boolean;
}

export function createJobsStore(api: JobsApi) {
  const jobs = new SvelteMap<string, Job>();
  const updates = new SvelteMap<string, ProgressUpdate>();
  const streams = new SvelteMap<string, AbortController>();
  const last = new SvelteMap<string, number>();
  const steps = new SvelteMap<string, readonly Step[]>();
  const polledSteps = new SvelteMap<string, readonly Step[]>();
  const unconfirmed = new SvelteMap<string, Set<string>>();
  const alternateAttempts = new SvelteMap<string, AlternateAttempt>();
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
        const history = steps.get(id) ?? [];
        const next = rememberStep(history, event.progress);
        if (next !== history) steps.set(id, next);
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
    const running = tracking && !disconnected ? [...jobs.values()].filter((job) => job.status === "running") : [];
    const analysis = running.filter((job) => job.lane !== "download" && job.kind !== "query");
    const downloads = running.filter((job) => job.lane === "download");
    const queries = running.filter((job) => job.kind === "query" && job.lane !== "download");
    // Give each work lane a stream before spending the remaining slots.
    const wanted = new SvelteSet([analysis[0], downloads[0], ...analysis.slice(1), ...downloads.slice(1), ...queries]
      .filter((job): job is Job => !!job).slice(0, 3).map((job) => job.id));
    for (const [id, stream] of streams) {
      if (!wanted.has(id)) {
        stream.abort();
        streams.delete(id);
        updates.delete(id);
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
        for (const id of jobs.keys()) {
          if (!current.has(id)) {
            jobs.delete(id);
            steps.delete(id);
            polledSteps.delete(id);
          }
        }
        for (const job of listed) {
          jobs.set(job.id, job);
          const history = polledSteps.get(job.id) ?? [];
          const next = rememberStep(history, job.progress);
          if (next !== history) polledSteps.set(job.id, next);
          if (!job.rerun_of) continue;
          const known = unconfirmed.get(job.rerun_of);
          if (known && !known.has(job.id)) unconfirmed.delete(job.rerun_of);
        }
        snapshot = listed;
        for (const id of updates.keys()) if (jobs.get(id)?.status !== "running") updates.delete(id);
        for (const id of last.keys()) if (jobs.get(id)?.status !== "running") last.delete(id);
        disconnected = false;
        updated = Date.now();
        syncStreams();
      } catch {
        if (!scope.signal.aborted) {
          disconnected = true;
          syncStreams();
        }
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

  function rerunIds(id: string) {
    return [...jobs.values()].filter((job) => job.rerun_of === id).map((job) => job.id);
  }

  return {
    jobs,
    alternateAttempts,
    alternateBlocksRerun: (id: string) => alternateAttempts.has(id),
    rerunPending: (id: string) => unconfirmed.has(id),
    rerunIds,
    noteUnconfirmedRerun(id: string, previousAttempts: readonly string[]) {
      if (rerunIds(id).every((attempt) => previousAttempts.includes(attempt))) {
        unconfirmed.set(id, new SvelteSet(previousAttempts));
      }
    },
    progress: (job: Job) => updates.get(job.id) ?? job.progress,
    steps: (job: Job) => {
      const observed = steps.get(job.id) ?? [];
      if (!observed.length) return polledSteps.get(job.id) ?? [];
      const current = updates.get(job.id) ?? job.progress;
      if (active(job) && !updates.has(job.id) && current?.step && observed.some(({ name }) => name === current.step)) return observed;
      return rememberStep(observed, current);
    },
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
