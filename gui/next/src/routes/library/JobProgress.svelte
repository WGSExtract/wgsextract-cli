<script lang="ts">
  import { fraction, type Job } from "../../jobs/api.ts";
  import { duration, jobHref, percent } from "../../jobs/format.ts";
  import { text } from "../../strings.ts";
  import { jobTitle } from "./model.ts";

  let { job, side = false }: { job: Job; side?: boolean } = $props();
  const value = $derived(job.progress?.fraction_scope === "step" ? undefined : fraction(job.progress));
  const eta = $derived(job.progress?.eta_s);
</script>

<a href={jobHref(job.id)} class="job-mini" class:rail-job={side}>
  <strong>{jobTitle(job)}</strong>
  {#if job.status === "running"}
    <progress aria-label={text.jobProgress} max="1" value={value}></progress>
    <small>{value === undefined ? text.progressUnknown : percent(value)} · {typeof eta === "number" && Number.isFinite(eta) && eta >= 0 ? text.timeLeft(duration(eta)) : text.timeUnknown}</small>
  {:else}
    <small>{text.queued}</small>
  {/if}
</a>

<style>
  .job-mini { display: grid; gap: 3px; min-inline-size: 0; min-width: 168px; text-decoration: none; font-size: 12px; font-weight: 400; }
  .job-mini:hover strong { text-decoration: underline; }
  strong { color: var(--c-text); overflow-wrap: anywhere; }
  small { font-size: 12px; color: var(--c-text-2); }
  .rail-job { padding: 10px; margin-block-end: 6px; border: 1px solid var(--v2-side-line); border-radius: var(--v2-r); }
  .rail-job strong { color: var(--v2-side-strong); }
  .rail-job small { color: var(--v2-side-text); }
  .rail-job progress { background: var(--v2-side-on); }
  .rail-job progress::-webkit-progress-bar { background: var(--v2-side-on); }
</style>
