import { SvelteMap } from "svelte/reactivity";
import { type Job } from "../jobs/api.ts";
import { ApiError, estimate, lookupJob, newJobId, start } from "../tools/api.ts";
import type { BatchItem, BatchPlan } from "./plan.ts";
import { eligibleItems } from "./plan.ts";

type Submission = { state: "checking" } | { state: "submitted" | "uncertain"; jobId: string }
  | { state: "failed"; reason: string };
export type BatchOutcome = { item: BatchItem; state: "waiting" | "running" | "queued" | "succeeded" | "failed" | "uncertain"; reason?: string; jobId?: string };

export function createBatchRun(jobs: () => ReadonlyMap<string, Job>, onSubmitted: (id: string) => void) {
  let plan = $state.raw<BatchPlan>();
  let submissionsPending = $state(false);
  const submissions = new SvelteMap<string, Submission>();
  const outcomes = $derived(plan ? eligibleItems(plan).map(outcome) : []);
  const complete = $derived(outcomes.filter(({ state }) => state === "succeeded" || state === "failed" || state === "uncertain").length);
  const succeeded = $derived(outcomes.filter(({ state }) => state === "succeeded").length);
  const busy = $derived(submissionsPending || complete < outcomes.length);
  const progress = $derived(plan && busy ? {
    label: `${plan.activity} ${Math.min(complete + 1, outcomes.length)} of ${outcomes.length}`,
    complete, total: outcomes.length,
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

  async function submit(next: BatchPlan, consent: boolean) {
    if (busy || (next.consent && !consent) || !eligibleItems(next).length) return;
    submissionsPending = true;
    submissions.clear();
    plan = next;
    try {
      // Check and submit in order. The server owns execution and its lane limits.
      for (const { id, eligibility } of next.items) {
        if (eligibility.kind !== "eligible") continue;
        const { op, params } = eligibility;
        submissions.set(id, { state: "checking" });
        try {
          const check = await estimate(op, params, AbortSignal.timeout(15_000));
          if (!check.ready) {
            submissions.set(id, { state: "failed", reason: check.diagnostics.map(({ message }) => message).join(" ") || "This job isn't ready." });
            continue;
          }
          const jobId = newJobId();
          try {
            const receipt = await start(op, params, jobId);
            submissions.set(id, { state: "submitted", jobId: receipt.id });
            onSubmitted(receipt.id);
          } catch (error) {
            if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") throw error;
            const found = await lookupJob(jobId, AbortSignal.timeout(5_000)).catch(() => undefined);
            const accepted = found?.op === op;
            submissions.set(id, { state: accepted ? "submitted" : "uncertain", jobId });
            onSubmitted(jobId);
          }
        } catch (error) {
          submissions.set(id, { state: "failed", reason: error instanceof ApiError ? error.message : "Could not check or queue this job." });
        }
      }
    } finally { submissionsPending = false; }
  }

  return {
    submit,
    get plan() { return plan; },
    get outcomes() { return outcomes; },
    get busy() { return busy; },
    get succeeded() { return succeeded; },
    get progress() { return progress; },
  };
}
