import { getContext, setContext, untrack } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { saveDesktopState } from "../settings/api.ts";
import {
  active,
  userJobs,
  type GlobalStreamUpdate,
  type Job,
  type JobStatus,
  type JobsApi,
  type Progress,
  type ProgressUpdate,
} from "./api.ts";
import { rememberStep, type ObservedStep } from "./details.ts";
import {
  IDLE_BACKOFF_POLLS,
  STREAM_RETRY_BASE_MS,
  STREAM_RETRY_MAX_MS,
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

type TerminalStatus = Exclude<JobStatus, "queued" | "running">;

interface JobSubscriber {
  onProgress?: (progress: Progress) => void;
  onStatus?: (status: JobStatus | "cancelling") => void;
  onSnapshot?: (job: Job | undefined) => void;
}

const FOCUS_DEBOUNCE_MS = 100;
const WAIT_FOR_JOB_MAX_RETRIES = 3;
const WAIT_FOR_JOB_RETRY_BASE_MS = 250;
const MISSING_JOB_MAX_RETRIES = 5;
const MISSING_JOB_RETRY_BASE_MS = 250;
const MISSING_JOB_RETRY_MAX_MS = 2_000;

function abortError(signal: AbortSignal, fallbackMessage?: string): Error {
  return signal.reason instanceof Error ? signal.reason : new DOMException(fallbackMessage ?? "Aborted", "AbortError");
}

function isNonRetryableFetchError(error: unknown): boolean {
  if (!error || typeof error !== "object" || !("status" in error) || typeof error.status !== "number") {
    return false;
  }
  return error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;
}

interface ManagedStream {
  controller: AbortController;
  healthy: boolean;
}

function isTerminalStatus(status: JobStatus | "cancelling"): status is TerminalStatus {
  return status === "succeeded" || status === "failed" || status === "cancelled" || status === "interrupted";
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
  const subscribers = new SvelteMap<string, SvelteSet<JobSubscriber>>();
  const scope = new AbortController();
  let snapshot = $state.raw<readonly Job[]>([]);
  let loading = $state(true);
  let complete = $state(false);
  let disconnected = $state(false);
  let updated = $state<number>();
  let snapshotRevision = $state(0);
  let globalStream: ManagedStream | undefined;
  let globalStreamId = 0;
  let globalStreamHealthy = $state(false);
  let globalStreamUnsupported = false;
  let globalFailures = 0;
  let globalRetryTimer: ReturnType<typeof setTimeout> | undefined;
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

  function isGlobalHealthy() {
    return globalStreamHealthy && Boolean(globalStream?.healthy && !globalStream.controller.signal.aborted);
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
      globalStreamHealthy: isGlobalHealthy(),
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

  function notifyProgress(id: string, progress: Progress) {
    const set = subscribers.get(id);
    if (!set) return;
    for (const listener of [...set]) listener.onProgress?.(progress);
  }

  function notifyStatus(id: string, status: JobStatus | "cancelling") {
    const set = subscribers.get(id);
    if (!set) return;
    for (const listener of [...set]) listener.onStatus?.(status);
  }

  function notifySnapshots() {
    for (const [id, set] of subscribers) {
      const job = jobs.get(id);
      for (const listener of [...set]) listener.onSnapshot?.(job);
    }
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
        syncStreams();
        void refresh();
      }
    }, FOCUS_DEBOUNCE_MS);
  }

  function recordStep(id: string, progress: ProgressUpdate | undefined, observedAt: number) {
    const history = steps.get(id) ?? [];
    const next = rememberStep(history, progress, observedAt);
    if (next !== history) steps.set(id, next);
  }

  function handleGlobalEvent(event: GlobalStreamUpdate) {
    const id = event.jobId;
    if (event.type === "removed") {
      updates.delete(id);
      last.delete(id);
      // An in-flight snapshot may still introduce this job after its removal.
      if (jobs.has(id) || pending) void reconcile(false);
      return;
    }
    if (event.type === "progress") {
      const seq = event.progress.seq;
      if (seq !== undefined) {
        if (seq <= (last.get(id) ?? -1)) return;
        last.set(id, seq);
      }
      updates.set(id, event.progress);
      recordStep(id, event.progress, ++revision);
      notifyProgress(id, event.progress);
      if (!jobs.has(id)) void reconcile(false);
      return;
    }
    notifyStatus(id, event.status);
    const existing = jobs.get(id);
    if (!existing) {
      void reconcile(false);
      return;
    }
    if (isTerminalStatus(event.status)) {
      if (active(existing)) {
        const nextJob: Job = { ...existing, status: event.status, ...(event.time ? { finished: event.time } : {}) };
        jobs.set(id, nextJob);
        serialized.set(id, JSON.stringify(nextJob));
        snapshot = [...jobs.values()];
        updated = Date.now();
      }
      updates.delete(id);
      last.delete(id);
      // Every connection replays the jobs the server still holds, mostly finished ones already listed.
      if (existing.status !== event.status) void reconcile(false);
    } else if (event.status !== "cancelling" && existing.status !== event.status) {
      const nextJob: Job = { ...existing, status: event.status };
      jobs.set(id, nextJob);
      serialized.set(id, JSON.stringify(nextJob));
      snapshot = [...jobs.values()];
      updated = Date.now();
      void reconcile(false);
    } else if (event.status === "cancelling") {
      void reconcile(false);
    }
  }

  function stopGlobalStream() {
    clearTimeout(globalRetryTimer);
    globalRetryTimer = undefined;
    globalStreamHealthy = false;
    if (globalStream) {
      globalStreamId += 1;
      const activeStream = globalStream;
      globalStream = undefined;
      activeStream.controller.abort();
    }
  }

  function openGlobalStream() {
    if (
      !started ||
      scope.signal.aborted ||
      disconnected ||
      globalStreamUnsupported ||
      globalStream ||
      typeof api.followGlobal !== "function"
    ) {
      return;
    }
    clearTimeout(globalRetryTimer);
    globalRetryTimer = undefined;
    const controller = new AbortController();
    const streamId = ++globalStreamId;
    const managed: ManagedStream = { controller, healthy: false };
    globalStream = managed;
    globalStreamHealthy = false;

    const markHealthy = () => {
      if (controller.signal.aborted || globalStreamId !== streamId || globalStream !== managed) return;
      if (!managed.healthy) {
        managed.healthy = true;
        globalStreamHealthy = true;
        globalFailures = 0;
        schedulePoll();
        // A job removed between the last snapshot and this subscription is never
        // replayed, and a healthy stream stops the list poll that would notice.
        void reconcile(false);
      }
    };

    void api
      .followGlobal(
        controller.signal,
        (event) => {
          if (controller.signal.aborted) return;
          markHealthy();
          handleGlobalEvent(event);
        },
        markHealthy
      )
      .then((result) => {
        if (result?.unsupported) {
          globalStreamUnsupported = true;
        }
      })
      .catch(() => {
        /* Reconnect with exponential backoff and reconcile via list poll. */
      })
      .finally(() => {
        if (globalStreamId === streamId && globalStream === managed) {
          globalStream = undefined;
          globalStreamHealthy = false;
        }
        if (scope.signal.aborted || controller.signal.aborted) return;
        if (globalStreamUnsupported) {
          syncStreams();
          schedulePoll();
          return;
        }
        globalFailures += 1;
        const delayMs = Math.min(STREAM_RETRY_BASE_MS * 2 ** (globalFailures - 1), STREAM_RETRY_MAX_MS);
        schedulePoll();
        if (!disconnected && !isHidden()) {
          globalRetryTimer = setTimeout(() => {
            globalRetryTimer = undefined;
            if (!scope.signal.aborted && !disconnected && !isHidden()) openGlobalStream();
          }, delayMs);
        }
      });
  }

  function followFallbackPerJob(id: string) {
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
            notifyProgress(id, event.progress);
          } else if (event.status !== "running" && event.status !== "queued") {
            notifyStatus(id, event.status);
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

  function closeAllFallbackStreams() {
    for (const [id, managed] of streams) {
      managed.controller.abort();
      streams.delete(id);
      updates.delete(id);
    }
  }

  function syncStreams() {
    if (!started || disconnected || scope.signal.aborted) {
      stopGlobalStream();
      closeAllFallbackStreams();
      return;
    }
    if (!globalStreamUnsupported && typeof api.followGlobal === "function") {
      closeAllFallbackStreams();
      if (!globalStream && !globalRetryTimer) openGlobalStream();
      return;
    }
    // Fallback for servers/mocks without GET /jobs/events.
    const nowMs = Date.now();
    const running = tracking && !disconnected ? userJobs(jobs.values()).filter((job) => job.status === "running") : [];
    const runningIds = new SvelteSet(running.map((job) => job.id));
    for (const id of streamBackoff.keys()) {
      if (!runningIds.has(id)) streamBackoff.delete(id);
    }
    const analysis = running.filter((job) => job.lane !== "download" && job.kind !== "query");
    const downloads = running.filter((job) => job.lane === "download");
    const queries = running.filter((job) => job.kind === "query" && job.lane !== "download");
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
      if (!streams.has(id) && canOpenStream(streamBackoff, id, nowMs)) followFallbackPerJob(id);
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
        const notModified = api.lastListUnchanged?.() === true && updated !== undefined && !disconnected;
        let changed = updated === undefined || disconnected;
        if (!notModified) {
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
        }
        snapshotRevision = observedAt;
        for (const id of updates.keys()) if (jobs.get(id)?.status !== "running") updates.delete(id);
        for (const id of last.keys()) if (jobs.get(id)?.status !== "running") last.delete(id);
        const hasActiveJobs = [...jobs.values()].some(active);
        unchangedIdlePolls = changed || hasActiveJobs ? 0 : Math.min(unchangedIdlePolls + 1, IDLE_BACKOFF_POLLS);
        disconnected = false;
        notifySnapshots();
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

  // Callers may subscribe inside effects; map reads and writes must not become
  // dependencies that cause the effect to tear down and re-subscribe itself.
  function subscribeJob(id: string, listener: JobSubscriber): () => void {
    return untrack(() => {
      let set = subscribers.get(id);
      if (!set) {
        set = new SvelteSet();
        subscribers.set(id, set);
      }
      set.add(listener);
      return () =>
        untrack(() => {
          const current = subscribers.get(id);
          if (!current) return;
          current.delete(listener);
          if (current.size === 0) subscribers.delete(id);
        });
    });
  }

  function watchJob(
    id: string,
    onProgress: (progress: Progress) => void,
    onFinished: (status: TerminalStatus) => void,
    onStopped?: () => void
  ): () => void {
    return untrack(() => {
      let done = false;
      let unsub: () => void = () => {};
      let checkedMissing = false;
      let failures = 0;
      let retryPending = false;
      let retryTimer: ReturnType<typeof setTimeout> | undefined;

      const cancelRetry = () => {
        clearTimeout(retryTimer);
        retryTimer = undefined;
        retryPending = false;
      };
      const cleanup = () => {
        cancelRetry();
        unsub();
        scope.signal.removeEventListener("abort", onDispose);
        if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
      };
      const onDispose = () => {
        done = true;
        cleanup();
      };
      const scheduleRetry = () => {
        clearTimeout(retryTimer);
        retryTimer = undefined;
        if (done || scope.signal.aborted || isHidden() || !retryPending) return;
        const delay = Math.min(MISSING_JOB_RETRY_BASE_MS * 2 ** Math.max(0, failures - 1), MISSING_JOB_RETRY_MAX_MS);
        retryTimer = setTimeout(() => {
          retryTimer = undefined;
          if (isHidden()) return;
          retryPending = false;
          checkedMissing = false;
          checkMissing();
        }, delay);
      };
      const onVisibility = () => scheduleRetry();

      const finish = (status: TerminalStatus) => {
        if (done) return;
        done = true;
        cleanup();
        onFinished(status);
      };

      const stop = () => {
        if (done) return;
        done = true;
        cleanup();
        onStopped?.();
      };

      // A healthy global stream can suppress snapshots. Retry transient lookups
      // independently, with a bounded backoff paused while this window is hidden.
      const checkMissing = () => {
        if (done || checkedMissing || !complete || scope.signal.aborted) return;
        if (isHidden()) {
          retryPending = true;
          return;
        }
        cancelRetry();
        checkedMissing = true;
        void api
          .get(id, scope.signal)
          .then((job) => {
            if (done || scope.signal.aborted) return;
            if (isTerminalStatus(job.status)) finish(job.status);
            else if (job.progress) onProgress(job.progress);
          })
          .catch((error: unknown) => {
            if (done || scope.signal.aborted) return;
            if (isNonRetryableFetchError(error)) stop();
            else {
              failures += 1;
              if (failures <= MISSING_JOB_MAX_RETRIES) {
                retryPending = true;
                scheduleRetry();
              } else {
                checkedMissing = false;
                failures = 0;
              }
            }
          });
      };

      const existing = jobs.get(id);
      if (existing) {
        if (isTerminalStatus(existing.status)) {
          queueMicrotask(() => finish(existing.status as TerminalStatus));
          return () => {
            done = true;
          };
        }
        const liveProgress = updates.get(id) ?? existing.progress;
        if (liveProgress) queueMicrotask(() => !done && onProgress(liveProgress));
      }

      unsub = subscribeJob(id, {
        onProgress(progress) {
          if (!done) onProgress(progress);
        },
        onStatus(status) {
          if (!done && isTerminalStatus(status)) finish(status);
        },
        onSnapshot(job) {
          if (done) return;
          if (!job) {
            checkMissing();
            return;
          }
          cancelRetry();
          checkedMissing = false;
          failures = 0;
          if (isTerminalStatus(job.status)) {
            finish(job.status);
          } else if (job.progress) {
            onProgress(updates.get(id) ?? job.progress);
          }
        },
      });

      scope.signal.addEventListener("abort", onDispose, { once: true });
      if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);

      if (!existing) {
        if (complete) checkMissing();
        else if (started && !disconnected) void reconcile(false);
      }

      return () =>
        untrack(() => {
          done = true;
          cleanup();
        });
    });
  }

  function waitForJob(id: string, signal: AbortSignal): Promise<Job> {
    if (signal.aborted) {
      return Promise.reject(abortError(signal));
    }
    if (scope.signal.aborted) {
      return Promise.reject(abortError(scope.signal, "Jobs store disposed"));
    }
    return new Promise<Job>((resolve, reject) => {
      const waitController = new AbortController();
      let settled = false;
      let fetchInFlight = false;
      let fetchFailures = 0;
      let retryTimer: ReturnType<typeof setTimeout> | undefined;
      let unsub: () => void = () => {};

      const cleanup = () => {
        clearTimeout(retryTimer);
        retryTimer = undefined;
        unsub();
        signal.removeEventListener("abort", onCallerAbort);
        scope.signal.removeEventListener("abort", onDisposeAbort);
        if (!waitController.signal.aborted) waitController.abort();
      };

      const succeed = (job: Job) => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(job);
      };

      const fail = (error: unknown) => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(error instanceof Error ? error : new Error(String(error)));
      };

      const onCallerAbort = () => {
        fail(abortError(signal));
      };

      const onDisposeAbort = () => {
        fail(abortError(scope.signal, "Jobs store disposed"));
      };

      const fetchFinal = () => {
        if (settled || fetchInFlight) return;
        clearTimeout(retryTimer);
        retryTimer = undefined;
        fetchInFlight = true;
        void api
          .get(id, waitController.signal)
          .then((full) => {
            fetchInFlight = false;
            if (settled) return;
            fetchFailures = 0;
            if (isTerminalStatus(full.status)) {
              succeed(full);
            }
          })
          .catch((error: unknown) => {
            fetchInFlight = false;
            if (settled) return;
            if (signal.aborted) {
              fail(abortError(signal));
              return;
            }
            if (scope.signal.aborted) {
              fail(abortError(scope.signal, "Jobs store disposed"));
              return;
            }
            fetchFailures += 1;
            if (isNonRetryableFetchError(error) || fetchFailures > WAIT_FOR_JOB_MAX_RETRIES) {
              fail(error);
              return;
            }
            const delayMs = WAIT_FOR_JOB_RETRY_BASE_MS * 2 ** (fetchFailures - 1);
            retryTimer = setTimeout(() => {
              retryTimer = undefined;
              if (!settled) fetchFinal();
            }, delayMs);
          });
      };

      signal.addEventListener("abort", onCallerAbort, { once: true });
      scope.signal.addEventListener("abort", onDisposeAbort, { once: true });

      unsub = subscribeJob(id, {
        onStatus(status) {
          if (!settled && isTerminalStatus(status)) fetchFinal();
        },
        onSnapshot(job) {
          if (!settled && job && isTerminalStatus(job.status)) fetchFinal();
        },
      });

      const existing = jobs.get(id);
      if (existing && isTerminalStatus(existing.status)) {
        fetchFinal();
        return;
      }

      void reconcile(false);
    });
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
    subscribeJob,
    watchJob,
    waitForJob,
    setTracking(value: boolean) {
      const entering = value && !tracking;
      tracking = value;
      syncStreams();
      schedulePoll();
      if (entering) void reconcile(true);
    },
    get globalStreamHealthy() {
      return isGlobalHealthy();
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
      stopGlobalStream();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onFocusOrVisible);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("focus", onFocusOrVisible);
      }
      closeAllFallbackStreams();
      subscribers.clear();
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
