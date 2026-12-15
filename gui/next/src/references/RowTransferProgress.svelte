<script lang="ts">
  import Status from "../components/Status.svelte";
  import { fraction, type Job } from "../jobs/api.ts";
  import { numberReported } from "../jobs/details.ts";
  import { bytes, duration, jobHref, transferRate } from "../jobs/format.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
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
  const transferFacts = $derived(
    [
      numberReported(progress?.bytes_done)
        ? j.transferred(
            bytes(progress.bytes_done),
            numberReported(progress.bytes_total) ? bytes(progress.bytes_total) : undefined
          )
        : "",
      numberReported(progress?.bytes_per_second) && progress.bytes_per_second > 0 && !store.disconnected
        ? transferRate(progress.bytes_per_second)
        : "",
      numberReported(progress?.eta_s) && !store.disconnected
        ? j.estimate(duration(progress.eta_s), progress.fraction_scope === "job")
        : "",
    ].filter(Boolean)
  );
  const progressClaims = getProgressClaims();
  $effect(() => (job.status === "running" ? progressClaims.claim(job.id) : undefined));
</script>

<div class="row-transfer">
  <Status tone="being_made">{job.cancel_requested ? j.stopping : statusLabel[job.status]}</Status>
  {#if job.status === "running"}
    <progress aria-label={j.progressFor(name)} max="1" value={fraction(progress)}></progress>
    {#if transferFacts.length}<small class="transfer-meta">{transferFacts.join(" · ")}</small>{/if}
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
