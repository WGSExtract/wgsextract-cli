import { getContext, setContext } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { saveDesktopState } from "../settings/api.ts";
import { active, userJobs, type Job, type JobsApi, type ProgressUpdate } from "./api.ts";
import { rememberStep, type ObservedStep } from "./details.ts";
import {
  IDLE_BACKOFF_POLLS,
  canOpenStream,
  nextPollDelayMs,
  recordStreamFailure,
  type StreamBackoffEntry,
} from "./polling.ts";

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

const FOCUS_DEBOUNCE_MS = 100;

interface ManagedStream {
  controller: AbortController;
  healthy: boolean;
}

export function createJobsStore(api: JobsApi) {
  const jobs = new SvelteMap<string, Job>();
  const serialized = new SvelteMap<string, string>();
  const updates = new SvelteMap<string, ProgressUpdate>();
  const streams = new SvelteMap<string, ManagedStream>();
  const streamBackoff = new SvelteMap<string, StreamBackoffEntry>();
  const last = new SvelteMap<string, number>();
  const steps = new SvelteMap<string, readonly ObservedStep[]>();
  const reruns = new SvelteMap<string, RerunAttempt>();
  const alternateAttempts = new SvelteMap<string, AlternateAttempt>();
  const dismissed = new SvelteSet<string>();
  const scope = new AbortController();
  let snapshot = $state.raw<readonly Job[]>([]);
  let loading = $state(true);
  let complete = $state(false);
  let disconnected = $state(false);
  let updated = $state<number>();
  let snapshotRevision = $state(0);
  let pending: Promise<void> | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let focusTimer: ReturnType<typeof setTimeout> | undefined;
  let started = false;
  let tracking = false;
  let revision = 0;
  let unchangedIdlePolls = 0;
  let bundleGeneration: number | undefined;

  function isHidden() {
    return typeof document !== "undefined" && document.hidden;
  }

  function pollDelayMs() {
    const activeJobIds = [...jobs.values()].filter(active).map((job) => job.id);
    const healthyStreamIds = new SvelteSet<string>();
    for (const [id, entry] of streams) {
      if (entry.healthy) healthyStreamIds.add(id);
    }
    return nextPollDelayMs({
      started,
      aborted: scope.signal.aborted,
      hidden: isHidden(),
      disconnected,
      activeJobIds,
      healthyStreamIds,
      unchangedIdlePolls,
    });
  }

  function schedulePoll() {
    clearTimeout(timer);
    timer = undefined;
    const delayMs = pollDelayMs();
    if (delayMs === undefined) return;
    timer = setTimeout(() => {
      timer = undefined;
      if (pollDelayMs() !== undefined) void refresh();
    }, delayMs);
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
      if (!scope.signal.aborted && !isHidden()) {
        unchangedIdlePolls = 0;
        void refresh();
      }
    }, FOCUS_DEBOUNCE_MS);
  }

  function recordStep(id: string, progress: ProgressUpdate | undefined, observedAt: number) {
    const history = steps.get(id) ?? [];
    const next = rememberStep(history, progress, observedAt);
    if (next !== history) steps.set(id, next);
  }

  function follow(id: string) {
    const controller = new AbortController();
    const managed: ManagedStream = { controller, healthy: false };
    streams.set(id, managed);
    let failed = false;
    let sawTerminal = false;
    const markHealthy = () => {
      if (controller.signal.aborted || streams.get(id) !== managed) return;
      if (!managed.healthy) {
        managed.healthy = true;
        streamBackoff.delete(id);
        schedulePoll();
      }
    };
    void api
      .follow(
        id,
        controller.signal,
        (event) => {
          if (controller.signal.aborted) return;
          markHealthy();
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
              sawTerminal = true;
              const nextJob = { ...job, status: event.status };
              jobs.set(id, nextJob);
              serialized.set(id, JSON.stringify(nextJob));
              controller.abort();
            }
            void reconcile(false);
          }
        },
        last.get(id),
        markHealthy
      )
      .catch(() => {
        if (!controller.signal.aborted) {
          failed = true;
          recordStreamFailure(streamBackoff, id, Date.now());
          updates.delete(id);
        }
      })
      .finally(() => {
        if (streams.get(id) === managed) {
          streams.delete(id);
          updates.delete(id);
          if (failed) {
            // Back off failed stream opens (such as 503 busy) and rely on timed list polling.
            schedulePoll();
          } else if (!controller.signal.aborted && !scope.signal.aborted) {
            if (!sawTerminal) {
              recordStreamFailure(streamBackoff, id, Date.now());
            }
            schedulePoll();
          } else {
            schedulePoll();
          }
        }
      });
  }

  function syncStreams() {
    const nowMs = Date.now();
    const running = tracking && !disconnected ? userJobs(jobs.values()).filter((job) => job.status === "running") : [];
    const runningIds = new SvelteSet(running.map((job) => job.id));
    for (const id of streamBackoff.keys()) {
      if (!runningIds.has(id)) streamBackoff.delete(id);
    }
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
    for (const [id, managed] of streams) {
      if (!wanted.has(id)) {
        managed.controller.abort();
        streams.delete(id);
        updates.delete(id);
      }
    }
    for (const id of wanted) {
      if (!streams.has(id) && canOpenStream(streamBackoff, id, nowMs)) follow(id);
    }
  }

  function refresh(connect = false) {
    pending ??= (async () => {
      // A slow snapshot can describe work that was superseded while it was in flight.
      const observedAt = ++revision;
      try {
        const listed = await api.list(scope.signal, connect);
        if (scope.signal.aborted) return;
        complete = api.lastListComplete?.() === true;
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
        const hasActiveJobs = [...jobs.values()].some(active);
        unchangedIdlePolls = changed || hasActiveJobs ? 0 : Math.min(unchangedIdlePolls + 1, IDLE_BACKOFF_POLLS);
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
    get complete() {
      return complete;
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
      for (const managed of streams.values()) managed.controller.abort();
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
