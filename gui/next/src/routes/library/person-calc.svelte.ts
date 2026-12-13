import { untrack } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { active, type Job, type Progress } from "../../jobs/api.ts";
import type { JobsStore } from "../../jobs/store.svelte.ts";
import type { Person } from "../../library.ts";
import { message } from "../../locale.ts";
import { ApiError, estimate, newJobId, start } from "../../tools/api.ts";
import {
  calcLaunchKey,
  classifyCalcPreflight,
  classifyCalcStartError,
  findActiveCalcJob,
  personCalcParams,
  type PersonCalcLaunchError,
  type PersonCalcOp,
} from "./person-calc.ts";

type LaunchEntry =
  | { state: "starting"; op: PersonCalcOp }
  | { state: "submitted"; op: PersonCalcOp; jobId: string; seenInStore: boolean }
  | { state: "error"; op: PersonCalcOp; error: PersonCalcLaunchError };

export interface PersonCalcState {
  starting: boolean;
  busy: boolean;
  job?: Job;
  jobId?: string;
  progress?: Progress;
  error?: PersonCalcLaunchError;
}

export function createPersonCalcRunner(options: {
  person: () => Person;
  jobs: () => JobsStore;
  onSubmitted?: (id: string) => void;
  onSucceeded?: (op: PersonCalcOp, id: string) => void;
}) {
  const entries = new SvelteMap<string, LaunchEntry>();
  const succeededNotified = new SvelteSet<string>();

  $effect(() => {
    const store = options.jobs();
    void store.updated;
    const currentJobs = store.jobs;
    untrack(() => {
      for (const [key, entry] of [...entries]) {
        if (entry.state !== "submitted") continue;
        const job = currentJobs.get(entry.jobId);
        if (!job) {
          if (entry.seenInStore) entries.delete(key);
          continue;
        }
        if (active(job)) {
          if (!entry.seenInStore) entries.set(key, { ...entry, seenInStore: true });
          continue;
        }
        entries.delete(key);
        if (job.status === "succeeded") {
          if (!succeededNotified.has(job.id)) {
            succeededNotified.add(job.id);
            options.onSucceeded?.(entry.op, job.id);
          }
        } else if (job.status === "failed" || job.status === "interrupted") {
          entries.set(key, {
            state: "error",
            op: entry.op,
            error: {
              diagnostic: job.error,
              fallback: message("next.personCalc.startFailed"),
              needsReferenceData: Boolean(
                job.error?.code === "analysis_data_missing" || job.error?.code === "public_data_missing"
              ),
            },
          });
        }
      }
    });
  });

  function stateFor(op: PersonCalcOp, scopeKey: string, filePath?: string): PersonCalcState {
    const store = options.jobs();
    const key = calcLaunchKey(op, scopeKey);
    const entry = entries.get(key);
    const trackedJobId = entry?.state === "submitted" ? entry.jobId : undefined;
    const job = findActiveCalcJob(store.jobs.values(), op, {
      filePath,
      person: options.person(),
      trackedJobId,
    });
    const starting = entry?.state === "starting";
    const jobId = job?.id ?? trackedJobId;
    const busy = Boolean(starting || job || trackedJobId);
    return {
      starting,
      busy,
      job,
      jobId,
      progress: job ? store.progress(job) : undefined,
      error: !busy && entry?.state === "error" ? entry.error : undefined,
    };
  }

  async function launch(op: PersonCalcOp, scopeKey: string, inputPath: string): Promise<void> {
    const key = calcLaunchKey(op, scopeKey);
    const current = stateFor(op, scopeKey, inputPath);
    if (current.busy) return;

    const personName = options.person().name;
    const origin = { surface: "person" as const, people: [personName] };
    const jobId = newJobId();
    const params = personCalcParams(op, inputPath);
    const store = options.jobs();

    entries.set(key, { state: "starting", op });

    try {
      const plan = await estimate(op, params, AbortSignal.timeout(15_000), { id: jobId, origin });
      if (typeof plan?.ready === "boolean" && !plan.ready) {
        entries.set(key, {
          state: "error",
          op,
          error: classifyCalcPreflight(plan, message("next.personCalc.preflightBlocked")),
        });
        return;
      }
    } catch (reason) {
      if (!(reason instanceof ApiError && reason.status === 404)) {
        if (reason instanceof ApiError && reason.status >= 400 && reason.status < 500) {
          entries.set(key, {
            state: "error",
            op,
            error: classifyCalcStartError(
              reason,
              message("next.personCalc.startFailed"),
              message("next.ui.guided.guidedRun.couldn-t-confirm-the-submission-check")
            ),
          });
        } else {
          entries.set(key, {
            state: "error",
            op,
            error: {
              fallback: message("next.personCalc.preflightUnavailable"),
              needsReferenceData: false,
            },
          });
        }
        return;
      }
    }

    try {
      const receipt = await start(op, params, jobId, AbortSignal.timeout(30_000), origin);
      const id = receipt?.id || jobId;
      entries.set(key, { state: "submitted", op, jobId: id, seenInStore: false });
      options.onSubmitted?.(id);
      void store.refresh();
    } catch (reason) {
      const launchError = classifyCalcStartError(
        reason,
        message("next.personCalc.startFailed"),
        message("next.ui.guided.guidedRun.couldn-t-confirm-the-submission-check")
      );
      entries.set(key, { state: "error", op, error: launchError });
      if (launchError.uncertain) void store.refresh();
    }
  }

  return {
    stateFor,
    launch,
  };
}

export type PersonCalcRunner = ReturnType<typeof createPersonCalcRunner>;
