<script lang="ts">
  import { onMount } from "svelte";
  import { message } from "../../locale.ts";
  import { fraction, type Job } from "../../jobs/api.ts";
  import { jobTitle, numberReported } from "../../jobs/details.ts";
  import { duration, elapsed, jobHref, percent } from "../../jobs/format.ts";
  import { jobsText, statusLabel } from "../../jobs/text.ts";
  import { text } from "../../strings.ts";
  let { job, person, side = false }: { job: Job; person?: string; side?: boolean } = $props();
  const progress = $derived(job.progress);
  const wholeJob = $derived(progress?.fraction_scope === "job");
  const value = $derived(progress?.fraction_scope === "step" ? undefined : fraction(progress));
  let now = $state(Date.now());
  onMount(() => {
    const timer = setInterval(() => {
      now = Date.now();
    }, 1000);
    return () => clearInterval(timer);
  });
  const status = $derived(
    progress?.stage === "download" && progress.message
      ? text.downloading(progress.message)
      : value === undefined
        ? ""
        : percent(value)
  );
  const eta = $derived(numberReported(progress?.eta_s) ? jobsText.estimate(duration(progress.eta_s), wholeJob) : "");
  const timeRunning = $derived(elapsed(job.started, now));
  const summary = $derived(
    [status, timeRunning && message("next.intake.elapsed", { time: timeRunning }), eta].filter(Boolean).join(" · ") ||
      text.running
  );
</script>

<a href={jobHref(job.id)} class="job-mini" class:rail-job={side}>
  <strong>{jobTitle(job, person)}</strong>
  {#if job.status === "running" && !job.cancel_requested}
    <progress aria-label={text.jobProgress} max="1" {value}></progress>
    <small>{summary}</small>
  {:else}
    <small>{job.cancel_requested && job.status === "running" ? jobsText.stopping : statusLabel[job.status]}</small>
  {/if}
</a>

<style>
  .job-mini {
    display: grid;
    gap: 3px;
    min-inline-size: 0;
    min-width: 168px;
    text-decoration: none;
    font-size: 12px;
    font-weight: 400;
  }
  .job-mini:hover strong {
    text-decoration: underline;
  }
  strong {
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  small {
    font-size: 12px;
    color: var(--c-text-2);
  }
  .rail-job {
    gap: 6px;
    padding: 10px;
    margin-block-end: 6px;
    border: 1px solid var(--v2-side-line);
    border-radius: 9px;
  }
  .rail-job:hover {
    background: var(--v2-side-hover);
  }
  .rail-job strong {
    color: var(--v2-side-strong);
    font-size: 13px;
  }
  .rail-job small {
    color: var(--v2-side-text);
  }
  .rail-job :is(progress, small) {
    margin: 0;
  }
  .rail-job progress {
    background: var(--v2-side-on);
  }
  .rail-job progress::-webkit-progress-bar {
    background: var(--v2-side-on);
  }
</style>
