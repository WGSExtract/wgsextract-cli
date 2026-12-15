<script lang="ts">
  import { tick } from "svelte";
  import { active, fraction, type Job, type JobsApi } from "../jobs/api.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
  import { jobTitle, numberReported } from "../jobs/details.ts";
  import { bytes, duration, jobHref, transferRate } from "../jobs/format.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j, statusLabel } from "../jobs/text.ts";
  import type { ReferenceSection } from "./routes.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    store,
    jobsApi,
    section,
    library,
    excludeIds,
  }: {
    store: JobsStore;
    jobsApi: JobsApi;
    section: ReferenceSection;
    library?: string;
    excludeIds?: ReadonlySet<string>;
  } = $props();
  let stopping = $state<string>();
  let requested = $state<Job>();
  let confirmation = $state<HTMLDialogElement>();
  let error = $state(false);
  const jobs = $derived(
    store.snapshot.filter(
      (job) =>
        active(job) &&
        job.lane === "download" &&
        !excludeIds?.has(job.id) &&
        (section === "examples"
          ? ["example-genome/download", "ref/test-genome"].includes(job.op)
          : section === "genomes"
            ? job.reference_download?.library === library
            : !job.reference_download &&
              job.op !== "ref/test-genome" &&
              (job.op.startsWith("ref/") || job.op.startsWith("vep/")))
    )
  );

  const progressClaims = getProgressClaims();
  $effect(() => {
    const releases = jobs.filter((job) => job.status === "running").map((job) => progressClaims.claim(job.id));
    return () => {
      for (const release of releases) release();
    };
  });

  async function stop(job: Job) {
    confirmation?.close();
    if (store.disconnected || !jobs.some(({ id, cancel_requested }) => id === job.id && !cancel_requested)) return;
    stopping = job.id;
    error = false;
    try {
      await jobsApi.cancel(job.id);
      await store.refresh();
    } catch {
      error = true;
    } finally {
      stopping = undefined;
    }
  }

  async function askStop(job: Job) {
    requested = job;
    await tick();
    confirmation?.showModal();
  }
</script>

{#if jobs.length}
  <section aria-label={t.activeTransfers}>
    <h2>{t.activeTransfers}</h2>
    {#if error}<p role="alert">{t.stopFailed}</p>{/if}
    <ul class="sheet sheet-rows">
      {#each jobs as job (job.id)}
        {@const progress = store.progress(job)}
        {@const name = job.reference_download?.code ?? jobTitle(job)}
        <li class="sheet-row">
          <div class="sheet-row-main">
            <a href={jobHref(job.id)}><strong>{name}</strong></a>
            <small>{job.cancel_requested ? j.stopping : statusLabel[job.status]}</small>
            {#if job.status === "running"}
              {@const transferFacts = [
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
              ].filter(Boolean)}
              <progress aria-label={j.progressFor(name)} max="1" value={fraction(progress)}></progress>
              {#if transferFacts.length}<small>{transferFacts.join(" · ")}</small>{/if}
            {/if}
          </div>
          <button
            class="utility-button"
            type="button"
            disabled={store.disconnected || !!job.cancel_requested || !!stopping}
            onclick={() => askStop(job)}
          >
            {j.stop}
          </button>
        </li>
      {/each}
    </ul>
  </section>
{/if}

<dialog class="job-dialog" bind:this={confirmation} aria-label={t.stopTransfer}>
  {#if requested}
    {@const job = requested}
    <h2>{t.stopTransfer}</h2>
    <p>{job.reference_download?.code ?? jobTitle(job)}</p>
    <div class="job-row job-dialog-actions">
      <button type="button" class="job-button" onclick={() => confirmation?.close()}>{j.keepRunning}</button>
      <button type="button" class="job-button job-danger" disabled={store.disconnected} onclick={() => stop(job)}>
        {j.confirmStop}
      </button>
    </div>
  {/if}
</dialog>

<style>
  h2 {
    margin-block: var(--section-gap) var(--section-heading-gap);
  }
  ul {
    list-style: none;
    padding: 0;
  }
  progress {
    max-width: 100%;
  }
</style>
