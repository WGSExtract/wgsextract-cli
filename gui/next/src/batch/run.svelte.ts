import { SvelteMap } from "svelte/reactivity";
import { type Job } from "../jobs/api.ts";
import { ApiError, estimate, lookupJob, newJobId, start } from "../tools/api.ts";
import type { BatchItem, BatchPlan } from "./plan.ts";
import { eligibleItems } from "./plan.ts";

type Submission = { state: "checking" } | { state: "submitted" | "uncertain"; jobId: string }
  | { state: "failed"; reason: string };
export type BatchOutcome = { item: BatchItem; state: "waiting" | "running" | "queued" | "succeeded" | "failed" | "uncertain"; reason?: string; jobId?: string };

export function createBatchRun(
  jobs: () => ReadonlyMap<string, Job>,
  refreshJobs: () => void,
  isCurrent: (item: BatchItem) => boolean,
) {
  let plan = $state.raw<BatchPlan>();
  let submissionsPending = $state(false);
  const submissions = new SvelteMap<string, Submission>();
  const items = new SvelteMap<string, BatchItem>();
  const outcomes = $derived([...items.values()].map(outcome));
  const current = $derived(plan ? eligibleItems(plan).map(outcome) : []);
  const complete = $derived(current.filter(({ state }) => state === "succeeded" || state === "failed").length);
  const succeeded = $derived(outcomes.filter(({ state }) => state === "succeeded").length);
  const busy = $derived(submissionsPending || current.some(({ state }) => state === "waiting" || state === "queued" || state === "running"));
  const progress = $derived(plan && busy ? {
    label: `${plan.activity} ${Math.min(complete + 1, current.length)} of ${current.length}`,
    complete, total: current.length,
  } : undefined);

  function outcome(item: BatchItem): BatchOutcome {
    const submission = submissions.get(item.id);
    if (!submission || submission.state === "checking") return { item, state: "waiting" };
    if (submission.state === "failed") return { item, state: "failed", reason: submission.reason };
    const { jobId } = submission;
    const job = jobs().get(jobId);
    if (!job) return { item, state: submission.state === "uncertain" ? "uncertain" : "queued", jobId };
    if (job.status === "succeeded" || job.status === "running" || job.status === "queued") {
      return { item, state: job.status, jobId };
    }
    return { item, state: "failed", jobId, reason: job.error?.message ??
      (job.status === "cancelled" ? "Job cancelled." : job.status === "interrupted" ? "Job interrupted." : "The job failed.") };
  }

  function isReserved(id: string) {
    const item = items.get(id);
    if (!item) return false;
    return ["waiting", "queued", "running", "uncertain"].includes(outcome(item).state);
  }

  async function send(item: BatchItem, jobId: string) {
    if (item.eligibility.kind !== "eligible") return;
    const { op, params } = item.eligibility;
    try {
      const receipt = await start(op, params, jobId);
      submissions.set(item.id, { state: "submitted", jobId: receipt.id });
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") throw error;
      const found = await lookupJob(jobId, AbortSignal.timeout(5_000)).catch(() => undefined);
      submissions.set(item.id, { state: found?.op === op ? "submitted" : "uncertain", jobId });
    }
  }

  function failed(item: BatchItem, error: unknown) {
    submissions.set(item.id, { state: "failed", reason: error instanceof ApiError ? error.message : "Could not check or queue this job." });
  }

  async function submit(next: BatchPlan, consent: boolean) {
    if (busy || (next.consent && !consent)) return;
    const candidates = eligibleItems(next).filter((item) => !isReserved(item.id) && isCurrent(item));
    if (!candidates.length) return;
    submissionsPending = true;
    for (const id of items.keys()) {
      if (isReserved(id)) continue;
      items.delete(id);
      submissions.delete(id);
    }
    plan = { ...next, items: candidates };
    for (const item of candidates) items.set(item.id, item);
    try {
      // Check and submit in order. The server owns execution and its lane limits.
      for (const item of candidates) {
        const { id, eligibility } = item;
        if (eligibility.kind !== "eligible") continue;
        const { op, params } = eligibility;
        submissions.set(id, { state: "checking" });
        try {
          if (!isCurrent(item)) {
            submissions.set(id, { state: "failed", reason: "The file changed. Review the current file before indexing it." });
            continue;
          }
          const check = await estimate(op, params, AbortSignal.timeout(15_000));
          if (!check.ready) {
            submissions.set(id, { state: "failed", reason: check.diagnostics.map(({ message }) => message).join(" ") || "This job isn't ready." });
            continue;
          }
          if (isCurrent(item)) {
            await send(item, newJobId());
          } else {
            submissions.set(id, { state: "failed", reason: "The file changed. Review the current file before indexing it." });
          }
        } catch (error) { failed(item, error); }
      }
    } finally {
      submissionsPending = false;
      refreshJobs();
    }
  }

  function canRetry(item: BatchItem) {
    return isCurrent(item) && outcome(item).state === "uncertain";
  }

  async function retry(item: BatchItem) {
    const submission = submissions.get(item.id);
    if (submission?.state !== "uncertain" || !canRetry(item)) return;
    submissions.set(item.id, { state: "checking" });
    // Re-use the original receipt ID: the server refuses a second job with it.
    try { await send(item, submission.jobId); }
    catch (error) { failed(item, error); }
    finally { refreshJobs(); }
  }

  return {
    submit,
    isReserved,
    canRetry,
    retry,
    get plan() { return plan; },
    get outcomes() { return outcomes; },
    get busy() { return busy; },
    get succeeded() { return succeeded; },
    get progress() { return progress; },
  };
}
