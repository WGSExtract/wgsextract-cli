<script lang="ts">
  import type { Person } from "../../library.ts";
  import { libraryRepairContext } from "../../tools/context.ts";
  import { tick } from "svelte";
  import OnlineOnlyDialog from "../../components/OnlineOnlyDialog.svelte";
  import {
    jobMayHaveStarted,
    JobRequestError,
    onlineOnlyName,
    type Job,
    type JobsApi,
    type OnlineOnlyApproval,
  } from "../../jobs/api.ts";
  import type { DownloadConsent as Consent } from "../../jobs/consent.ts";
  import { jobTitle } from "../../jobs/details.ts";
  import DownloadConsent from "../../jobs/DownloadConsent.svelte";
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import JobFailure from "../../jobs/JobFailure.svelte";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { jobsText } from "../../jobs/text.ts";
  import { message } from "../../locale.ts";
  import JobProgress from "./JobProgress.svelte";

  let { job, api, store, person }: { job: Job; api?: JobsApi; store: JobsStore; person: Person } = $props();
  let consent = $state<{ details: Consent; onlineOnly?: OnlineOnlyApproval }>();
  let onlineOnly = $state<{
    approval?: string;
    name: string;
    references: string[];
    digest?: string;
    changed: boolean;
  }>();
  let onlineDialog = $state<HTMLDialogElement>();
  let failed = $state(false);
  const pending = $derived(store.rerunState(job.id));

  async function review(approval?: string, approvedOnlineOnly?: OnlineOnlyApproval) {
    if (!api || store.disconnected || store.alternateAttempts.has(job.id)) return;
    const previous = job.id;
    const attempt = store.reserveRerun(previous);
    if (!attempt) return;
    failed = false;
    onlineOnly = undefined;
    try {
      const next = await api.rerun(previous, false, approval, true, approvedOnlineOnly);
      if (!next?.id || next.id === previous) throw new Error("Missing rerun receipt");
      attempt.markAccepted(next.id);
    } catch (error) {
      if (error instanceof JobRequestError && error.consent) {
        consent = { details: error.consent, onlineOnly: approvedOnlineOnly };
      } else if (error instanceof JobRequestError && error.status === 409 && error.code === "file_online_only") {
        onlineOnly = {
          approval,
          name: onlineOnlyName(error.message, jobTitle(job), error.onlineOnly?.files),
          references: error.onlineOnly?.references ?? [],
          digest: error.onlineOnly?.digest,
          changed: Boolean(approvedOnlineOnly?.digest),
        };
        await tick();
        onlineDialog?.showModal();
      } else {
        if (jobMayHaveStarted(error)) attempt.markUncertain();
        failed = true;
      }
    } finally {
      attempt.release();
      if (!consent && !onlineOnly) void store.refresh();
    }
  }
</script>

<aside aria-label={message("next.intake.attentionTitle")}>
  <JobFailure
    {job}
    repairContext={libraryRepairContext(
      {
        repair: job.error?.repair ?? job.result?.error?.repair,
        path: job.inputs?.paths.length === 1 ? job.inputs.paths[0] : undefined,
      },
      [person]
    )}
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
    consent={consent.details}
    analysis
    dismiss={() => {
      consent = undefined;
    }}
    accept={(approval: string) => {
      const approvedOnlineOnly = consent?.onlineOnly;
      consent = undefined;
      void review(approval, approvedOnlineOnly);
    }}
  />
{/if}

<OnlineOnlyDialog
  bind:dialog={onlineDialog}
  name={onlineOnly?.name ?? ""}
  references={onlineOnly?.references}
  changed={onlineOnly?.changed}
  confirm={() => {
    const request = onlineOnly;
    onlineOnly = undefined;
    if (request) void review(request.approval, { digest: request.digest });
  }}
/>
