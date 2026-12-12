import { getContext, setContext } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { saveDesktopState } from "../settings/api.ts";
import { active, userJobs, type Job, type JobsApi, type ProgressUpdate } from "./api.ts";
import { rememberStep, type ObservedStep } from "./details.ts";

export interface AlternateAttempt {
  id: string;
  folder: string;
  status: "sending" | "finding" | "pending" | "resend" | "refused" | "accepted";
  error?: string;
  errorCode?: string;
  collapsed?: boolean;
}

export interface RerunReservation {
  /** Release a definite refusal without unlocking an accepted or uncertain request. */
  release(): void;
  /** Keep an accepted retry locked until Jobs lists that exact attempt. */
  markAccepted(childId: string): void;
  /** Keep the lock until Jobs finds the attempt or the user explicitly unlocks it. */
  markUncertain(): void;
}

type RerunAttempt =
  | { state: "accepted"; childId: string }
  | ({ known: ReadonlySet<string> } & ({ state: "sending" } | { state: "uncertain"; after: number }));

const POLL_INTERVAL_MS = 5_000;
const FOCUS_DEBOUNCE_MS = 100;

export function createJobsStore(api: JobsApi) {
  const jobs = new SvelteMap<string, Job>();
  const serialized = new SvelteMap<string, string>();
  const updates = new SvelteMap<string, ProgressUpdate>();
  const streams = new SvelteMap<string, AbortController>();
  const last = new SvelteMap<string, number>();
  const steps = new SvelteMap<string, readonly ObservedStep[]>();
  const reruns = new SvelteMap<string, RerunAttempt>();
  const alternateAttempts = new SvelteMap<string, AlternateAttempt>();
  const dismissed = new SvelteSet<string>();
  const scope = new AbortController();
  let snapshot = $state.raw<readonly Job[]>([]);
  let loading = $state(true);
  let disconnected = $state(false);
  let updated = $state<number>();
  let snapshotRevision = $state(0);
  let pending: Promise<void> | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let focusTimer: ReturnType<typeof setTimeout> | undefined;
  let started = false;
  let tracking = false;
  let revision = 0;
  let bundleGeneration: number | undefined;

  function isHidden() {
    return typeof document !== "undefined" && document.hidden;
  }

  function needsPolling() {
    if (!started || scope.signal.aborted || isHidden()) return false;
    if (disconnected) return true;
    const activeJobs = [...jobs.values()].filter(active);
    if (activeJobs.length === 0) return false;
    return !activeJobs.every((job) => streams.has(job.id));
  }

  function schedulePoll() {
    clearTimeout(timer);
    timer = undefined;
    if (!needsPolling()) return;
    timer = setTimeout(() => {
      timer = undefined;
      if (needsPolling()) void refresh();
    }, POLL_INTERVAL_MS);
  }

  function onFocusOrVisible() {
    if (!started || scope.signal.aborted) return;
    if (isHidden()) {
      clearTimeout(timer);
      timer = undefined;
      clearTimeout(focusTimer);
      focusTimer = undefined;
      return;
    }
    clearTimeout(focusTimer);
    focusTimer = setTimeout(() => {
      focusTimer = undefined;
      if (!scope.signal.aborted && !isHidden()) void refresh();
    }, FOCUS_DEBOUNCE_MS);
  }

  function recordStep(id: string, progress: ProgressUpdate | undefined, observedAt: number) {
    const history = steps.get(id) ?? [];
    const next = rememberStep(history, progress, observedAt);
    if (next !== history) steps.set(id, next);
  }

  function follow(id: string) {
    const stream = new AbortController();
    streams.set(id, stream);
    void api
      .follow(
        id,
        stream.signal,
        (event) => {
          if (stream.signal.aborted) return;
          if (event.type === "progress") {
            const seq = event.progress.seq;
            if (seq !== undefined) {
              if (seq <= (last.get(id) ?? -1)) return;
              last.set(id, seq);
            }
            updates.set(id, event.progress);
            recordStep(id, event.progress, ++revision);
          } else if (event.status !== "running" && event.status !== "queued") {
            const job = jobs.get(id);
            if (job && active(job) && event.status !== "cancelling") {
              const nextJob = { ...job, status: event.status };
              jobs.set(id, nextJob);
              serialized.set(id, JSON.stringify(nextJob));
              stream.abort();
            }
            void reconcile(false);
          }
        },
        last.get(id)
      )
      .catch(() => {
        if (!stream.signal.aborted) {
          // The next snapshot reconciles after connection loss or a busy wait pool.
          updates.delete(id);
        }
      })
      .finally(() => {
        if (streams.get(id) === stream) {
          streams.delete(id);
          updates.delete(id);
          if (!stream.signal.aborted && !scope.signal.aborted) {
            void reconcile(false);
          } else {
            schedulePoll();
          }
        }
      });
  }

  function syncStreams() {
    const running = tracking && !disconnected ? userJobs(jobs.values()).filter((job) => job.status === "running") : [];
    const analysis = running.filter((job) => job.lane !== "download" && job.kind !== "query");
    const downloads = running.filter((job) => job.lane === "download");
    const queries = running.filter((job) => job.kind === "query" && job.lane !== "download");
    // Give each work lane a stream before spending the remaining slots.
    const wanted = new SvelteSet(
      [analysis[0], downloads[0], ...analysis.slice(1), ...downloads.slice(1), ...queries]
        .filter((job): job is Job => !!job)
        .slice(0, 3)
        .map((job) => job.id)
    );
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
      // A slow snapshot can describe work that was superseded while it was in flight.
      const observedAt = ++revision;
      try {
        const listed = await api.list(scope.signal, connect);
        if (scope.signal.aborted) return;
        let changed = updated === undefined || disconnected;
        const current = new SvelteSet(listed.map((job) => job.id));
        for (const id of jobs.keys()) {
          if (!current.has(id)) {
            jobs.delete(id);
            serialized.delete(id);
            steps.delete(id);
            changed = true;
          }
        }
        for (const job of listed) {
          const encoded = JSON.stringify(job);
          if (serialized.get(job.id) !== encoded) {
            serialized.set(job.id, encoded);
            jobs.set(job.id, job);
            changed = true;
          }
          recordStep(job.id, job.progress, observedAt);
          if (!job.rerun_of) continue;
          const attempt = reruns.get(job.rerun_of);
          if (
            (attempt?.state === "accepted" && attempt.childId === job.id) ||
            (attempt?.state === "uncertain" && !attempt.known.has(job.id))
          )
            reruns.delete(job.rerun_of);
        }
        if (changed) {
          snapshot = listed;
          updated = Date.now();
        }
        snapshotRevision = observedAt;
        for (const id of updates.keys()) if (jobs.get(id)?.status !== "running") updates.delete(id);
        for (const id of last.keys()) if (jobs.get(id)?.status !== "running") last.delete(id);
        disconnected = false;
        syncStreams();
        schedulePoll();
      } catch {
        if (!scope.signal.aborted) {
          disconnected = true;
          syncStreams();
          schedulePoll();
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

  function canAllowRerun(id: string) {
    const attempt = reruns.get(id);
    return (
      attempt?.state === "uncertain" &&
      !disconnected &&
      typeof jobs.get(id)?.output_count === "number" &&
      snapshotRevision > attempt.after
    );
  }

  function reserveRerun(id: string): RerunReservation | undefined {
    if (scope.signal.aborted || reruns.has(id)) return;
    const attempt: RerunAttempt = { state: "sending", known: new SvelteSet(rerunIds(id)) };
    reruns.set(id, attempt);
    return {
      release() {
        if (reruns.get(id) === attempt) reruns.delete(id);
      },
      markAccepted(childId) {
        if (reruns.get(id) !== attempt) return;
        if (jobs.get(childId)?.rerun_of === id) reruns.delete(id);
        else reruns.set(id, { state: "accepted", childId });
      },
      markUncertain() {
        if (reruns.get(id) !== attempt) return;
        if (rerunIds(id).every((child) => attempt.known.has(child))) {
          reruns.set(id, { ...attempt, state: "uncertain", after: revision });
        } else {
          reruns.delete(id);
        }
      },
    };
  }

  return {
    jobs,
    dismissed,
    restoreDismissals(ids: string[] | undefined, generation?: number) {
      if (generation !== undefined) bundleGeneration = generation;
      for (const id of ids ?? []) dismissed.add(id);
    },
    async dismiss(id: string, demo: boolean) {
      if (!demo) {
        const state = await saveDesktopState<{ dismissedJobIDs?: string[] }>(
          { dismissJobID: id },
          bundleGeneration,
          scope.signal
        );
        if (!state?.dismissedJobIDs?.includes(id)) throw new Error("Missing dismissal receipt");
      }
      dismissed.add(id);
    },
    alternateAttempts,
    reserveRerun,
    rerunState: (id: string) => reruns.get(id)?.state,
    canAllowRerun,
    allowRerun(id: string) {
      return canAllowRerun(id) && reruns.delete(id);
    },
    progress: (job: Job) => updates.get(job.id) ?? job.progress,
    steps: (job: Job) => steps.get(job.id) ?? [],
    setTracking(value: boolean) {
      const entering = value && !tracking;
      tracking = value;
      syncStreams();
      schedulePoll();
      if (entering) void reconcile(true);
    },
    get loading() {
      return loading;
    },
    get snapshot() {
      return snapshot;
    },
    get hasActive() {
      return !disconnected && [...jobs.values()].some(active);
    },
    get disconnected() {
      return disconnected;
    },
    get updated() {
      return updated;
    },
    refresh: () => reconcile(false),
    connect: () => reconcile(true),
    start() {
      if (started) return;
      started = true;
      if (typeof document !== "undefined") {
        document.addEventListener("visibilitychange", onFocusOrVisible);
      }
      if (typeof window !== "undefined") {
        window.addEventListener("focus", onFocusOrVisible);
      }
      void refresh();
    },
    dispose() {
      started = false;
      scope.abort();
      clearTimeout(timer);
      timer = undefined;
      clearTimeout(focusTimer);
      focusTimer = undefined;
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onFocusOrVisible);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("focus", onFocusOrVisible);
      }
      for (const stream of streams.values()) stream.abort();
    },
  };
}

export type JobsStore = ReturnType<typeof createJobsStore>;

const JOBS_STORE_CONTEXT = Symbol("jobs-store");

export function provideJobsStore(store: JobsStore): JobsStore {
  setContext(JOBS_STORE_CONTEXT, store);
  return store;
}

export function sharedJobsStore(): JobsStore | undefined {
  return getContext<JobsStore | undefined>(JOBS_STORE_CONTEXT);
}
