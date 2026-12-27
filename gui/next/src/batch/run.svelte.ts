import { message } from "../locale.ts";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { type Job } from "../jobs/api.ts";
import { pollWhileVisible } from "../poll-visible.ts";
import {
  ApiError,
  estimate,
  lookupJob,
  newJobId,
  start,
  startAnalysisBatch,
  type Diagnostic,
  type ToolJob,
} from "../tools/api.ts";
import type { Params } from "../tools/schema.ts";
import type { BatchItem, BatchPlan } from "./plan.ts";
import { eligibleItems } from "./plan.ts";
import { batchText as t } from "./strings.ts";

type Submission =
  | { state: "checking" }
  | { state: "submitted" | "uncertain"; jobId: string; batch?: Admission }
  | { state: "failed"; reason: string; diagnostic?: Partial<Diagnostic> }
  | { state: "cancelled" };
export type BatchOutcome = {
  item: BatchItem;
  state: "waiting" | "running" | "queued" | "succeeded" | "failed" | "uncertain" | "cancelled";
  reason?: string;
  diagnostic?: Partial<Diagnostic>;
  jobId?: string;
  job?: Job;
};

interface BatchScope {
  controller: AbortController;
  ids: Set<string>;
  stops: Map<string, Promise<void>>;
}
type Member = { item: BatchItem; id: string; op: string; params: Params };
type Admission = { op?: string; members: Member[]; run: BatchScope };

export function createBatchRun(
  jobs: () => ReadonlyMap<string, Job>,
  refreshJobs: () => void,
  isCurrent: (item: BatchItem) => boolean,
  cancelJob: (id: string) => Promise<unknown>,
  waitForJob: (id: string, signal: AbortSignal) => Promise<Job | ToolJob> = waitForBatchJob
) {
  let plan = $state.raw<BatchPlan>();
  let submissionsPending = $state(false);
  let stopPending = $state(0);
  let stopping = $state(false);
  let cancelError = $state("");
  let scope: BatchScope | undefined;
  const submissions = new SvelteMap<string, Submission>();
  const items = new SvelteMap<string, BatchItem>();
  const cancelled = new SvelteSet<string>();
  const outcomes = $derived([...items.values()].map(outcome));
  const current = $derived(plan ? eligibleItems(plan).map(outcome) : []);
  const complete = $derived(current.filter(({ state }) => ["succeeded", "failed", "cancelled"].includes(state)).length);
  const succeeded = $derived(outcomes.filter(({ state }) => state === "succeeded").length);
  const busy = $derived(
    submissionsPending ||
      stopPending > 0 ||
      current.some(({ state }) => state === "waiting" || state === "queued" || state === "running")
  );
  const progress = $derived(
    plan && busy
      ? {
          label: stopping
            ? t.stopping
            : message("next.batch.progress", {
                activity: plan.activity,
                current: Math.min(complete + 1, current.length),
                total: current.length,
              }),
          complete,
          total: current.length,
        }
      : undefined
  );

  function outcome(item: BatchItem): BatchOutcome {
    const submission = submissions.get(item.id);
    if (!submission || submission.state === "checking") return { item, state: "waiting" };
    if (submission.state === "failed") {
      return { item, state: "failed", reason: submission.reason, diagnostic: submission.diagnostic };
    }
    if (submission.state === "cancelled") return { item, state: "cancelled" };
    const { jobId } = submission;
    const job = jobs().get(jobId);
    if (!job) return { item, state: submission.state === "uncertain" ? "uncertain" : "queued", jobId };
    if (job.status === "succeeded" || job.status === "running" || job.status === "queued") {
      return { item, state: job.status, jobId, job };
    }
    if (job.status === "cancelled") return { item, state: "cancelled", jobId, reason: job.error?.message };
    return {
      item,
      state: "failed",
      jobId,
      job,
      reason:
        job.error?.message ??
        message(job.status === "interrupted" ? "next.batch.jobInterrupted" : "next.batch.jobFailed"),
    };
  }

  function isReserved(id: string) {
    const item = items.get(id);
    if (!item) return false;
    return ["waiting", "queued", "running", "uncertain"].includes(outcome(item).state);
  }

  function requestStop(run: BatchScope, id: string) {
    const stored = run.stops.get(id);
    if (stored) return stored;
    const job = jobs().get(id);
    if (job && job.status !== "queued" && job.status !== "running") return Promise.resolve();
    stopPending += 1;
    const stop = cancelJob(id)
      .catch(() => {
        run.stops.delete(id);
        cancelError = t.cancelFailed;
      })
      .then(() => {})
      .finally(() => {
        stopPending -= 1;
        refreshJobs();
      });
    run.stops.set(id, stop);
    return stop;
  }

  function track(run: BatchScope, id: string) {
    run.ids.add(id);
    return run.controller.signal.aborted ? requestStop(run, id) : Promise.resolve();
  }

  function cancel() {
    if (!scope || (!busy && !cancelError) || (stopping && !cancelError)) return;
    cancelError = "";
    stopping = true;
    scope.controller.abort();
    for (const { item } of current) cancelled.add(item.id);
    for (const id of scope.ids) void requestStop(scope, id);
    refreshJobs();
  }

  async function send(item: BatchItem, jobId: string, run?: BatchScope) {
    if (item.eligibility.kind !== "eligible") return;
    const { op, params } = item.eligibility;
    try {
      const receipt = await start(op, params, jobId, AbortSignal.timeout(30_000), {
        surface: "batch",
        people: item.person ? [item.person.name] : undefined,
      });
      submissions.set(item.id, { state: "submitted", jobId: receipt.id });
      if (run) await track(run, receipt.id);
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") throw error;
      const found = await lookupJob(jobId, AbortSignal.timeout(5_000)).catch(() => undefined);
      submissions.set(item.id, { state: found?.op === op ? "submitted" : "uncertain", jobId });
      if (run) await track(run, jobId);
    }
  }

  function failed(item: BatchItem, error: unknown) {
    submissions.set(item.id, {
      state: "failed",
      reason: error instanceof Error ? error.message : message("next.batch.submitFailed"),
      ...(error instanceof ApiError ? { diagnostic: { code: error.code, message: error.message } } : {}),
    });
  }

  async function sendGroup(batch: Admission) {
    let confirmed = false;
    try {
      const request = batch.op
        ? { op: batch.op, jobs: batch.members.map(({ id, params }) => ({ id, params })) }
        : { jobs: batch.members.map(({ id, op, params }) => ({ id, op, params })) };
      const { ids } = await startAnalysisBatch(request, AbortSignal.timeout(batch.op ? 30_000 : 60_000));
      confirmed =
        Array.isArray(ids) &&
        ids.length === request.jobs.length &&
        request.jobs.every(({ id }, index) => ids[index] === id);
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
        for (const { item } of batch.members)
          failed(item, error.status === 404 ? new Error(t.batchUnavailable) : error);
        return;
      }
    }
    await Promise.all(
      batch.members.map(({ item, id }) => {
        submissions.set(item.id, { state: confirmed ? "submitted" : "uncertain", jobId: id, batch });
        return track(batch.run, id);
      })
    );
  }

  async function submit(next: BatchPlan, consent: boolean) {
    if (busy || (next.consent && !consent)) return;
    const candidates = eligibleItems(next).filter((item) => !isReserved(item.id));
    if (!candidates.length || (next.durableCallers && candidates.length !== next.items.length)) return;
    const durable = next.durableAnalysis || next.durableCallers;
    const run: BatchScope = { controller: new AbortController(), ids: new SvelteSet(), stops: new SvelteMap() };
    scope = run;
    const signal = run.controller.signal;
    stopping = false;
    cancelError = "";
    submissionsPending = true;
    for (const id of items.keys()) {
      if (isReserved(id)) continue;
      items.delete(id);
      submissions.delete(id);
      cancelled.delete(id);
    }
    plan = { ...next, items: candidates };
    for (const item of candidates) items.set(item.id, item);
    try {
      // Start reviewed transfers together before a long download can expire the other approvals.
      const preparations = new SvelteMap(
        candidates.flatMap((item) => {
          const entry = item.eligibility;
          return entry.kind === "eligible" && entry.prepare && isCurrent(item)
            ? [
                [
                  item.id,
                  entry.prepare({ signal, track: (id) => track(run, id) }).then(
                    () => ({ ok: true as const }),
                    (error: unknown) => ({ ok: false as const, error })
                  ),
                ] as const,
              ]
            : [];
        })
      );
      let earlierQueryPending = false;
      const ready: Member[] = [];
      // Check and submit in order. The server owns execution and its lane limits.
      for (const item of candidates) {
        const { id, eligibility } = item;
        if (eligibility.kind !== "eligible") continue;
        const { op, params, query } = eligibility;
        const stale = next.staleReason ?? message("next.batch.fileChanged");
        submissions.set(id, { state: "checking" });
        try {
          signal.throwIfAborted();
          if (query && earlierQueryPending) {
            submissions.set(id, { state: "failed", reason: t.waitingForQuery });
            continue;
          }
          if (!isCurrent(item)) {
            submissions.set(id, { state: "failed", reason: stale });
            continue;
          }
          const prepared = await preparations.get(id);
          if (prepared && !prepared.ok) throw prepared.error;
          signal.throwIfAborted();
          const jobId = eligibility.jobId ?? newJobId();
          if (!durable || eligibility.prepare) {
            const check = await estimate(op, params, AbortSignal.any([signal, AbortSignal.timeout(15_000)]), {
              id: jobId,
              origin: { surface: "batch" },
            });
            signal.throwIfAborted();
            if (!check.ready) {
              const primary = check.diagnostics.find((entry) => entry.severity === "error") ?? check.diagnostics[0];
              submissions.set(id, {
                state: "failed",
                reason: check.diagnostics.map((entry) => entry.message).join(" ") || message("next.batch.notReady"),
                ...(primary ? { diagnostic: primary } : {}),
              });
              continue;
            }
          }
          if (isCurrent(item)) {
            if (durable) {
              ready.push({ item, id: jobId, op, params });
              continue;
            }
            await send(item, jobId, run);
            // Queries bypass the worker lane.
            if (query) {
              const submission = submissions.get(id);
              earlierQueryPending =
                submission?.state !== "submitted" ||
                signal.aborted ||
                !(await waitForJob(jobId, AbortSignal.any([signal, AbortSignal.timeout(120_000)])).catch(
                  () => undefined
                ));
            }
          } else {
            submissions.set(id, { state: "failed", reason: stale });
          }
        } catch (error) {
          if (signal.aborted) submissions.set(id, { state: "cancelled" });
          else failed(item, error);
        }
      }
      if (signal.aborted) {
        for (const { item } of ready) submissions.set(item.id, { state: "cancelled" });
        await Promise.all(preparations.values());
      } else if (durable) {
        const members = ready.filter(({ item }) => {
          if (isCurrent(item)) return true;
          failed(item, new Error(next.staleReason ?? t.sourceChanged));
          return false;
        });
        if (next.durableCallers && members.length !== candidates.length) {
          for (const { item } of members) failed(item, new Error(next.staleReason ?? t.sourceChanged));
        } else if (members.length) await sendGroup({ op: next.durableAnalysis, members, run });
      }
    } finally {
      submissionsPending = false;
      refreshJobs();
    }
  }

  function canRetry(item: BatchItem) {
    const submission = submissions.get(item.id);
    return (
      !cancelled.has(item.id) &&
      isCurrent(item) &&
      outcome(item).state === "uncertain" &&
      (submission?.state !== "uncertain" ||
        !submission.batch ||
        (!submission.batch.run.controller.signal.aborted &&
          submission.batch.members.every(
            ({ item }) => submissions.get(item.id)?.state === "uncertain" && isCurrent(item)
          )))
    );
  }

  async function retry(item: BatchItem) {
    const submission = submissions.get(item.id);
    if (submission?.state !== "uncertain" || !canRetry(item)) return;
    if (submission.batch) {
      for (const member of submission.batch.members) submissions.set(member.item.id, { state: "checking" });
      try {
        await sendGroup(submission.batch);
      } finally {
        refreshJobs();
      }
      return;
    }
    submissions.set(item.id, { state: "checking" });
    // Re-use the original receipt ID: the server refuses a second job with it.
    try {
      await send(item, submission.jobId, plan?.items.includes(item) ? scope : undefined);
    } catch (error) {
      failed(item, error);
    } finally {
      refreshJobs();
    }
  }

  return {
    submit,
    cancel,
    isReserved,
    canRetry,
    retry,
    get plan() {
      return plan;
    },
    get outcomes() {
      return outcomes;
    },
    get busy() {
      return busy;
    },
    get stopping() {
      return stopping;
    },
    get cancelError() {
      return cancelError;
    },
    get succeeded() {
      return succeeded;
    },
    get progress() {
      return progress;
    },
  };
}

export function waitForBatchJob(id: string, signal: AbortSignal): Promise<ToolJob> {
  if (signal.aborted) {
    return Promise.reject(signal.reason instanceof Error ? signal.reason : new DOMException("Aborted", "AbortError"));
  }
  return new Promise<ToolJob>((resolve, reject) => {
    let settled = false;
    const onAbort = () => {
      if (settled) return;
      settled = true;
      stop();
      reject(signal.reason instanceof Error ? signal.reason : new DOMException("Aborted", "AbortError"));
    };
    const stop = pollWhileVisible(
      async (pollSignal) => {
        try {
          const job = await lookupJob(id, AbortSignal.any([pollSignal, AbortSignal.timeout(15_000)]));
          if (!["queued", "running", "cancelling"].includes(job.status)) {
            if (!settled) {
              settled = true;
              signal.removeEventListener("abort", onAbort);
              resolve(job);
            }
            return null;
          }
          return 750;
        } catch (error) {
          if (!settled) {
            settled = true;
            signal.removeEventListener("abort", onAbort);
            reject(error instanceof Error ? error : new Error(String(error)));
          }
          return null;
        }
      },
      750,
      { signal }
    );
    signal.addEventListener("abort", onAbort, { once: true });
  });
}
