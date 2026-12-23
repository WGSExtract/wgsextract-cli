<script lang="ts">
  import type { RepairContext } from "../tools/context.ts";
  import { message } from "../locale.ts";
  import type { Job } from "./api.ts";
  import FailureNotice from "./FailureNotice.svelte";
  import { jobHref } from "./format.ts";
  import { canReviewDownload, needsPublicData, publicDataHref } from "./recovery.ts";

  let {
    job,
    repairContext,
    inline = false,
    review,
    reviewDisabled,
    reviewButton = $bindable(),
  }: {
    job: Job;
    repairContext?: RepairContext;
    inline?: boolean;
    review?: () => void;
    reviewDisabled?: boolean;
    reviewButton?: HTMLButtonElement;
  } = $props();
  const diagnostic = $derived({
    ...job.error,
    ...job.result?.error,
    repair: job.error?.repair ?? job.result?.error?.repair,
    repair_op: job.error?.repair_op ?? job.result?.error?.repair_op,
  });
</script>

<FailureNotice
  {inline}
  {diagnostic}
  {repairContext}
  advice={job.failure}
  op={job.op}
  kind={job.status === "interrupted" ? "interrupted" : "failed"}
  announce={inline ? undefined : "status"}
  fallback={job.status === "cancelled" ? message("next.context.downloadStopped") : undefined}
  actions={needsPublicData(job) || canReviewDownload(job) ? fixes : undefined}
/>

{#snippet fixes()}
  {#if canReviewDownload(job) && review}
    <button
      type="button"
      class="ui-button"
      data-size="small"
      data-kind={inline ? undefined : "primary"}
      bind:this={reviewButton}
      disabled={reviewDisabled}
      onclick={review}
    >
      {message("next.jobs.reviewDownloadRetry")}
    </button>
  {:else if canReviewDownload(job) && needsPublicData(job)}
    <a class="ui-button" data-size="small" href={jobHref(job.id)}>{message("next.jobs.reviewDownloadRetry")}</a>
  {:else if needsPublicData(job) && job.failure?.reason !== "offline"}
    <a class="ui-button" data-size="small" href={publicDataHref(job)}>{message("next.settings.reviewReferences")}</a>
  {/if}
{/snippet}
