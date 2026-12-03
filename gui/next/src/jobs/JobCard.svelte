<script lang="ts">
  import { Download, ListTodo } from "@lucide/svelte";
  import { active, fraction, type Job, type JobsApi, type Progress } from "./api.ts";
  import { bytes, duration, jobHref, percent, time } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import { jobsText as text, statusLabel } from "./text.ts";

  let { job, progress, api, locked, rerunLocked, stop, rerun }: {
    job: Job; progress?: Progress; api: JobsApi; locked: boolean; rerunLocked: boolean;
    stop: () => void; rerun: (resume: boolean) => void;
  } = $props();
  const running = $derived(job.status === "running");
  const value = $derived(fraction(progress));
  const canResume = $derived(job.status === "interrupted" && job.supports_step_resume);
  const download = $derived(job.lane === "download");
</script>

<article class="job-card" aria-label={job.op}>
  <div class="job-row">
    {#if download}<Download size={17} aria-hidden="true" />
    {:else}<ListTodo size={17} aria-hidden="true" />{/if}
    <strong class="job-grow">{job.op}</strong>
    <span class="job-status" data-status={job.status}>
      <span class="job-dot" aria-hidden="true"></span>
      {job.cancel_requested && running ? text.stopping : statusLabel[job.status]}
    </span>
  </div>
  {#if running}
    <div class="job-progress">
      <div class="job-row job-muted">
        <span class="job-grow">{progress?.step ?? progress?.stage ?? text.working}</span>
        {#if value !== undefined}
          <span>{progress?.fraction_scope === "job" ? percent(value) : text.stepPercent(percent(value))}</span>
        {/if}
      </div>
      <progress aria-label={text.progressFor(job.op)} max="1" {value}></progress>
      <p class="job-muted">
        {#if progress?.bytes_done !== undefined}
          {text.transferred(bytes(progress.bytes_done), progress.bytes_total === undefined ? undefined : bytes(progress.bytes_total))}
        {:else if progress?.stage !== "start"}{progress?.message ?? ""}{/if}
        {#if progress?.eta_s !== undefined} · {text.estimate(duration(progress.eta_s))}{/if}
        {#if job.started} <span>{text.started(time(job.started))}</span>{/if}
      </p>
    </div>
    <JobLog id={job.id} {api} />
  {:else if job.status === "queued"}
    <p class="job-muted">{text.waiting}</p>
  {:else if job.error}
    <p class="job-muted">{job.error.message ?? text.unknownDiagnostic}</p>
  {/if}
  {#if !active(job)}
    <div class="job-row job-muted">
      {#if job.finished}<time datetime={job.finished}>{time(job.finished, true)}</time>{/if}
      {#if job.output_count}<span>{text.outputCount(job.output_count)}</span>{/if}
      {#if job.warning_count}<span class="job-warning">{text.warningCount(job.warning_count)}</span>{/if}
    </div>
  {/if}
  <div class="job-row">
    {#if active(job)}
      <button type="button" class="job-button job-danger" disabled={locked || !!job.cancel_requested} onclick={stop}>{text.stop}</button>
    {:else}
      <a class="job-button" href={jobHref(job.id)}>{text.viewResult}</a>
      {#if download}
        {#if job.status !== "succeeded" && job.started}
          <button type="button" class="job-button" disabled={rerunLocked} onclick={() => rerun(true)}>{text.resumeDownload}</button>
        {/if}
      {:else if !["bam/remove-source", "ref/library-delete"].includes(job.op)}
        {#if canResume}
          <button type="button" class="job-button" disabled={rerunLocked} onclick={() => rerun(true)}>{text.resume}</button>
        {/if}
        <button type="button" class="job-button" disabled={rerunLocked} onclick={() => rerun(false)}>{text.startOver}</button>
        {#if canResume}<span class="job-muted">{text.resumeHelp}</span>{/if}
      {/if}
    {/if}
  </div>
</article>
