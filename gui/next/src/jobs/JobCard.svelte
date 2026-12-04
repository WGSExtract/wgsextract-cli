<script lang="ts">
  import { Download, ListTodo } from "@lucide/svelte";
  import { tick } from "svelte";
  import { active, fraction, type Job, type JobsApi, type Progress } from "./api.ts";
  import AlternateOutput from "./AlternateOutput.svelte";
  import { numberReported, recoveryLink, type Step } from "./details.ts";
  import { bytes, duration, jobHref, percent, time } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import { canRedirect } from "./recovery.ts";
  import StepTimeline from "./StepTimeline.svelte";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobsText as text, statusLabel } from "./text.ts";

  let { job, title, progress, steps, api, store, locked, rerunLocked, stale, demo, stop, rerun, refresh }: {
    job: Job; title: string; progress?: Progress; steps: readonly Step[]; api: JobsApi;
    store: JobsStore; locked: boolean; rerunLocked: boolean; stale: boolean; demo: boolean;
    stop: () => void; rerun: (resume: boolean) => void; refresh: () => void;
  } = $props();
  let alternate = $state(false);
  const alternateAttempt = $derived(store.alternateAttempts.get(job.id));
  const alternateOpen = $derived(alternate || (!!alternateAttempt && !alternateAttempt.collapsed));
  const alternateStarted = $derived(alternateOpen || !!alternateAttempt);
  const rerunState = $derived(store.rerunState(job.id));
  let choose = $state<HTMLButtonElement>();
  let rerunAction = $state<HTMLButtonElement>();
  const running = $derived(job.status === "running");
  const value = $derived(fraction(progress));
  const canResume = $derived(job.status === "interrupted" && job.supports_step_resume);
  const download = $derived(job.lane === "download");
  const recovery = $derived(recoveryLink(job.error?.code, job.error?.repair_op));
  const queueReasons = new Map([
    ["analysis_slot", "Waiting for an analysis slot."],
    ["download_slot", "Waiting for a download slot."],
    ["output_folder", "Waiting for another job to release its output folder."],
  ]);

  async function closeAlternate() {
    alternate = false;
    await tick();
    choose?.focus();
  }

  async function allowRerun() {
    if (!locked && store.allowRerun(job.id)) {
      await tick();
      rerunAction?.focus();
    }
  }
</script>

<article class="job-card" aria-label={title}>
  <div class="job-row">
    {#if download}<Download size={17} aria-hidden="true" />
    {:else}<ListTodo size={17} aria-hidden="true" />{/if}
    <strong class="job-grow">{title}</strong>
    <span class="job-status" data-status={job.status}>
      <span class="job-dot" aria-hidden="true"></span>
      {job.cancel_requested && running ? text.stopping : statusLabel[job.status]}
    </span>
  </div>
  {#if steps.length}
    <StepTimeline {steps} {title} />
  {:else if running && !download}
    <p class="job-muted">{text.stepsUnknown}</p>
  {/if}
  {#if running}
    <div class="job-progress">
      <div class="job-row job-muted">
        <span class="job-grow">{progress?.step ?? progress?.stage ?? text.working}</span>
        {#if value !== undefined}
          <span>{progress?.fraction_scope === "job" ? percent(value) : text.stepPercent(percent(value))}</span>
        {/if}
      </div>
      <progress aria-label={text.progressFor(title)} max="1" {value}></progress>
      <p class="job-muted">
        {#if numberReported(progress?.bytes_done)}
          {text.transferred(bytes(progress.bytes_done), progress.bytes_total === undefined ? undefined : bytes(progress.bytes_total))}
        {:else if progress?.stage !== "start"}{progress?.message ?? ""}{/if}
      </p>
      <p class="job-muted">
        {#if !stale && numberReported(progress?.eta_s)}
          {text.estimate(duration(progress.eta_s), progress.fraction_scope === "job")}
        {:else}
          {text.etaUnknown}
        {/if}
        {#if job.started} <span>{text.started(time(job.started))}</span>{/if}
      </p>
    </div>
    <JobLog id={job.id} {api} />
  {:else if job.status === "queued"}
    <p class="job-muted">{!stale && job.queue?.reason ? queueReasons.get(job.queue.reason) ?? text.queueReasonUnknown : text.queueReasonUnknown}</p>
    <p class="job-muted">
      {!stale && numberReported(job.queue?.position, 1) && Number.isInteger(job.queue.position)
        ? text.queuePosition(job.queue.position) : text.queuePositionUnknown}
      · {!stale && numberReported(job.queue?.eta_s) ? text.queueEta(duration(job.queue.eta_s)) : text.queueEtaUnknown}
    </p>
  {:else if job.error}
    <p class="job-muted">{job.error.message ?? text.unknownDiagnostic} {#if job.error.code}<code>{job.error.code}</code>{/if}</p>
    <JobLog id={job.id} {api} />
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
      {#if recovery}<a class="job-button" href={recovery.href}>{recovery.label}</a>{/if}
      {#if !demo && canRedirect(job)}
        <button type="button" class="job-button" bind:this={choose} aria-expanded={alternateOpen}
          disabled={locked || alternateOpen || !!rerunState} onclick={() => { alternate = true; }}>
          {alternateAttempt?.collapsed ? "Continue output recovery" : text.alternate}
        </button>
      {/if}
      {#if rerunState === "sending"}
        <span class="job-muted" role="status">{text.rerunSending}</span>
      {:else if rerunState === "accepted"}
        <span class="job-muted" role="status">{text.rerunAccepted}</span>
      {:else if rerunState === "uncertain"}
        {#if store.canAllowRerun(job.id)}
          <button type="button" class="job-button" disabled={locked} onclick={allowRerun}>{text.allowRerun}</button>
          <span class="job-muted">{text.allowRerunHelp}</span>
        {:else}
          <span class="job-muted" role="status">{text.rerunWaiting}</span>
        {/if}
      {:else if download}
        {#if job.status !== "succeeded" && job.started}
          <button type="button" class="job-button" bind:this={rerunAction} disabled={rerunLocked} onclick={() => rerun(true)}>{text.resumeDownload}</button>
        {/if}
      {:else if !["bam/remove-source", "ref/library-delete"].includes(job.op)}
        {#if canResume}
          <button type="button" class="job-button" disabled={rerunLocked || alternateStarted} onclick={() => rerun(true)}>{text.resume}</button>
        {/if}
        <button type="button" class="job-button" bind:this={rerunAction} disabled={rerunLocked || alternateStarted} onclick={() => rerun(false)}>{text.startOver}</button>
        {#if canResume}<span class="job-muted">{text.resumeHelp}</span>{/if}
      {/if}
    {/if}
  </div>
  {#if alternateOpen}
    <AlternateOutput {job} {api} {store} locked={locked || !!rerunState} close={closeAlternate} submitted={refresh} />
  {/if}
</article>
