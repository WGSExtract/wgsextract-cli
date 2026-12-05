<script lang="ts">
  import type { Job } from "./api.ts";
  import { numberReported } from "./details.ts";
  import { duration } from "./format.ts";
  import JobIdentity from "./JobIdentity.svelte";
  import { message } from "../locale.ts";
  import { originLabel } from "./origin.ts";
  import { jobLabel, type JobSubject } from "./subjects.ts";
  import { jobsText as text } from "./text.ts";

  let {
    job,
    subject,
    title,
    inputs,
    blocker,
    locked,
    stale,
    stop,
  }: {
    job: Job;
    subject: JobSubject;
    title: string;
    inputs: string;
    blocker?: string;
    locked: boolean;
    stale: boolean;
    stop: () => void;
  } = $props();
  const queue = $derived(stale ? undefined : job.queue);
  const origin = $derived(originLabel(job, subject.people[0]?.name));
  const reason = $derived(queueReason(queue?.reason));
  const position = $derived(
    numberReported(queue?.position, 1) && Number.isInteger(queue.position) ? text.queuePosition(queue.position) : ""
  );
  const eta = $derived(numberReported(queue?.eta_s) ? text.queueEta(duration(queue.eta_s)) : "");

  function queueReason(reason?: string) {
    switch (reason) {
      case "analysis_slot":
      case "download_slot":
        if (blocker) return message("next.jobs.queueBlockingJob", { job: blocker });
        return message(reason === "analysis_slot" ? "next.jobs.queueAnalysisSlot" : "next.jobs.queueDownloadSlot");
      case "output_folder":
        return blocker
          ? message("next.jobs.queueBlockingFolder", { job: blocker })
          : message("next.jobs.queueOutputFolder");
      case "batch_pending":
        return message("next.jobs.queueBatchPending");
      case "stopping":
        return message("next.jobs.queueStopping");
      default:
        return text.queueReasonUnknown;
    }
  }
</script>

<article class="sheet-row" aria-label={jobLabel(title, inputs)}>
  <JobIdentity people={subject.people} download={job.lane === "download"} />
  <div class="sheet-row-main">
    <strong>{title}</strong>
    {#if inputs || origin}
      <p class="job-muted">
        {#if inputs}<span title={subject.paths.join("\n") || undefined}>{inputs}</span>{/if}
        {inputs && origin ? " · " : ""}{origin}
      </p>
    {/if}
    <p class="job-muted">{[reason, position, eta].filter(Boolean).join(" · ")}</p>
  </div>
  <button type="button" class="job-button" disabled={locked || !!job.cancel_requested} onclick={stop}>
    {job.lane === "download" ? message("next.jobs.removeDownload") : message("next.jobs.cancelQueued")}
  </button>
</article>

<style>
  article {
    flex-wrap: wrap;
  }
  .sheet-row-main {
    flex-basis: 12rem;
  }
  p {
    margin: 0;
  }
</style>
