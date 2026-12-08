<script lang="ts">
  import Status from "../components/Status.svelte";
  import { fraction, type Job } from "../jobs/api.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
  import { numberReported } from "../jobs/details.ts";
  import { bytes, duration, jobHref } from "../jobs/format.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j, statusLabel } from "../jobs/text.ts";

  let {
    job,
    name,
    store,
  }: {
    job: Job;
    name: string;
    store: JobsStore;
  } = $props();

  const progress = $derived(store.progress(job));
  const progressClaims = getProgressClaims();
  $effect(() => (job.status === "running" ? progressClaims.claim(job.id) : undefined));
</script>

<div class="row-transfer">
  <Status tone="being_made">{job.cancel_requested ? j.stopping : statusLabel[job.status]}</Status>
  {#if job.status === "running"}
    <progress aria-label={j.progressFor(name)} max="1" value={fraction(progress)}></progress>
    <small class="transfer-meta">
      {#if numberReported(progress?.bytes_done)}
        {j.transferred(
          bytes(progress.bytes_done),
          numberReported(progress.bytes_total) ? bytes(progress.bytes_total) : undefined
        )} ·
      {/if}
      {numberReported(progress?.eta_s) && !store.disconnected
        ? j.estimate(duration(progress.eta_s), progress.fraction_scope === "job")
        : j.etaUnknown}
    </small>
  {/if}
  <a class="transfer-link" href={jobHref(job.id)}>{j.result}</a>
</div>

<style>
  .row-transfer {
    display: grid;
    gap: 4px;
    min-inline-size: 0;
  }
  progress {
    inline-size: 100%;
    max-inline-size: 14rem;
    margin: 0;
  }
  .transfer-meta {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-variant-numeric: tabular-nums;
  }
  .transfer-link {
    color: var(--c-primary);
    font-size: var(--fs-xs);
    justify-self: start;
  }
</style>
