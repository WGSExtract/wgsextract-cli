<script lang="ts">
  import { jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "../../jobs/api.ts";
  import type { DownloadConsent as Consent } from "../../jobs/consent.ts";
  import DownloadConsent from "../../jobs/DownloadConsent.svelte";
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import JobFailure from "../../jobs/JobFailure.svelte";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { jobsText } from "../../jobs/text.ts";
  import { message } from "../../locale.ts";
  import JobProgress from "./JobProgress.svelte";

  let { job, api, store }: { job: Job; api?: JobsApi; store: JobsStore } = $props();
  let consent = $state<Consent>();
  let failed = $state(false);
  const pending = $derived(store.rerunState(job.id));

  async function review(approval?: string) {
    if (!api || store.disconnected || store.alternateAttempts.has(job.id)) return;
    const previous = job.id;
    const attempt = store.reserveRerun(previous);
    if (!attempt) return;
    failed = false;
    try {
      const next = await api.rerun(previous, false, approval, true);
      if (!next?.id || next.id === previous) throw new Error("Missing rerun receipt");
      attempt.markAccepted(next.id);
    } catch (error) {
      if (error instanceof JobRequestError && error.consent) {
        consent = error.consent;
      } else {
        if (jobMayHaveStarted(error)) attempt.markUncertain();
        failed = true;
      }
    } finally {
      attempt.release();
      if (!consent) void store.refresh();
    }
  }
</script>

<aside aria-label={message("next.intake.attentionTitle")}>
  <JobFailure
    {job}
    review={api ? () => void review() : undefined}
    reviewDisabled={!!pending || store.disconnected || store.alternateAttempts.has(job.id)}
  />
  <JobProgress {job} />
  {#if failed}
    <FailureNotice
      fallback={pending === "uncertain" ? jobsText.rerunWaiting : jobsText.actionError}
      announce="alert"
      inline
    />
  {:else if pending === "accepted"}
    <p role="status">{jobsText.rerunAccepted}</p>
  {/if}
</aside>

{#if consent}
  <DownloadConsent
    {consent}
    analysis
    dismiss={() => {
      consent = undefined;
    }}
    accept={(approval: string) => {
      consent = undefined;
      void review(approval);
    }}
  />
{/if}
