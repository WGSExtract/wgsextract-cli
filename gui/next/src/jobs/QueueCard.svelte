<script lang="ts">
  import type { Job } from "./api.ts";
  import { numberReported } from "./details.ts";
  import { duration } from "./format.ts";
  import JobIdentity from "./JobIdentity.svelte";
  import { jobsText as text } from "./text.ts";

  let {
    job,
    person,
    title,
    locked,
    stale,
    stop,
  }: {
    job: Job;
    person?: string;
    title: string;
    locked: boolean;
    stale: boolean;
    stop: () => void;
  } = $props();
  const queueReasons = new Map([
    ["analysis_slot", "Waiting for an analysis slot."],
    ["download_slot", "Waiting for a download slot."],
    ["output_folder", "Waiting for another job to release its output folder."],
  ]);
  const queue = $derived(stale ? undefined : job.queue);
</script>

<article class="sheet-row" aria-label={title}>
  <JobIdentity {person} download={job.lane === "download"} />
  <div class="sheet-row-main">
    <strong>{title}</strong>
    <p class="job-muted">{queueReasons.get(queue?.reason ?? "") ?? text.queueReasonUnknown}</p>
    <p class="job-muted">
      {numberReported(queue?.position, 1) && Number.isInteger(queue.position)
        ? text.queuePosition(queue.position)
        : text.queuePositionUnknown}
      · {numberReported(queue?.eta_s) ? text.queueEta(duration(queue.eta_s)) : text.queueEtaUnknown}
    </p>
  </div>
  <button type="button" class="job-button" disabled={locked || !!job.cancel_requested} onclick={stop}>
    {job.lane === "download" ? "Remove" : "Cancel"}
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
