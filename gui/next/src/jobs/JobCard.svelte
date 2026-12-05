<script lang="ts">
  import { message } from "../locale.ts";
  import { tick } from "svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import Status from "../components/Status.svelte";
  import { fraction, type Job, type JobsApi, type Progress } from "./api.ts";
  import AlternateOutput from "./AlternateOutput.svelte";
  import { numberReported, recoveryLink, type Step } from "./details.ts";
  import { bytes, duration, jobHref, percent, time } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import JobIdentity from "./JobIdentity.svelte";
  import { canRedirect, canResumeDownload } from "./recovery.ts";
  import { repairTarget } from "../tools/context.ts";
  import StepTimeline from "./StepTimeline.svelte";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobsText as text, statusLabel } from "./text.ts";

  let {
    job,
    person,
    title,
    progress,
    steps,
    api,
    store,
    locked,
    rerunLocked,
    stale,
    demo,
    stop,
    rerun,
    refresh,
  }: {
    job: Job;
    person?: string;
    title: string;
    progress?: Progress;
    steps: readonly Step[];
    api: JobsApi;
    store: JobsStore;
    locked: boolean;
    rerunLocked: boolean;
    stale: boolean;
    demo: boolean;
    stop: () => void;
    rerun: (resume: boolean) => void;
    refresh: () => void;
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
  const repair = $derived(job.error?.repair && repairTarget(job.error, job.op));
  const recovery = $derived(repair || recoveryLink(job.error?.code, job.error?.repair_op));
  const measuredJob = $derived(progress?.fraction_scope === "job" ? value : undefined);
  const measuredStep = $derived(
    !download &&
      steps.some((step) => step.name === progress?.step && step.status === "running") &&
      progress?.fraction_scope === "step"
      ? value
      : undefined
  );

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
    <JobIdentity {person} {download} />
    <strong class="job-grow">{title}</strong>
    <span class="job-muted">
      <Status
        tone={stale && running ? "neutral" : running ? "being_made" : job.status === "failed" ? "failed" : "needs_fix"}
      >
        {#if job.cancel_requested && running}{text.stopping}
        {:else if stale && running}{message("next.ui.jobs.jobCard.last-reported-running")}
        {:else if measuredJob !== undefined}
          {running ? percent(measuredJob) : `${statusLabel[job.status]} at ${percent(measuredJob)}`}
        {:else}{statusLabel[job.status]}{/if}
        {#if running && !stale && numberReported(progress?.eta_s)}
          · {text.estimate(duration(progress.eta_s), progress.fraction_scope === "job")}
        {/if}
      </Status>
    </span>
  </div>
  {#if steps.length && !download}
    <StepTimeline
      {steps}
      {title}
      activeStep={running ? progress?.step : undefined}
      value={measuredStep}
      showTrack={steps.length > 1 || !running || measuredStep !== undefined}
    />
  {/if}
  {#if running}
    <div class="job-progress">
      {#if measuredStep === undefined}
        {#if !steps.length || download}
          <div class="job-row job-muted">
            <span class="job-grow">{progress?.step ?? progress?.stage ?? text.working}</span>
            {#if value !== undefined && progress?.fraction_scope !== "job"}<span>
                {text.stepPercent(percent(value))}
              </span>{/if}
          </div>
        {/if}
        <progress aria-label={text.progressFor(title)} max="1" {value}></progress>
      {/if}
      <div class="job-row job-muted progress-facts">
        {#if numberReported(progress?.bytes_done)}
          <span>
            {text.transferred(
              bytes(progress.bytes_done),
              progress.bytes_total === undefined ? undefined : bytes(progress.bytes_total)
            )}
          </span>
        {:else if progress?.stage !== "start" && progress?.message}<span>{progress.message}</span>{/if}
        {#if !numberReported(progress?.eta_s) || stale}<span>{text.etaUnknown}</span>{/if}
        {#if job.started}<span>{text.started(time(job.started))}</span>{/if}
      </div>
    </div>
    <JobLog id={job.id} {api} {running} />
    <div class="job-row job-card-actions">
      <button type="button" class="job-button job-danger" disabled={locked || !!job.cancel_requested} onclick={stop}>
        {text.stop}
      </button>
    </div>
  {:else}
    <StateNotice
      inline
      kind={job.status === "interrupted" ? "interrupted" : "failed"}
      title={job.error?.message ??
        (job.status === "cancelled" ? "The download stopped before it finished." : text.unknownDiagnostic)}
    >
      {#snippet description()}
        {#if job.error?.code}<code>{job.error.code}</code>{job.finished ? " · " : ""}{/if}
        {#if job.finished}<time datetime={job.finished}>{time(job.finished, true)}</time>{/if}
      {/snippet}
    </StateNotice>
    <JobLog id={job.id} {api} />
    <div class="job-row job-card-actions">
      <a class="job-button" href={jobHref(job.id)}>{text.viewResult}</a>
      {#if recovery}<a class="job-button" href={recovery.href} onclick={repair?.remember}>{recovery.label}</a>{/if}
      {#if !demo && canRedirect(job)}
        <button
          type="button"
          class="job-button"
          bind:this={choose}
          aria-expanded={alternateOpen}
          disabled={locked || alternateOpen || !!rerunState}
          onclick={() => {
            alternate = true;
          }}
        >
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
        {#if canResumeDownload(job)}
          <button
            type="button"
            class="job-button"
            bind:this={rerunAction}
            disabled={rerunLocked}
            onclick={() => rerun(true)}
          >
            {text.resumeDownload}
          </button>
        {/if}
      {:else if !["bam/remove-source", "ref/library-delete"].includes(job.op)}
        {#if canResume}
          <button
            type="button"
            class="job-button"
            disabled={rerunLocked || alternateStarted}
            onclick={() => rerun(true)}
          >
            {text.resume}
          </button>
        {/if}
        <button
          type="button"
          class="job-button"
          bind:this={rerunAction}
          disabled={rerunLocked || alternateStarted}
          onclick={() => rerun(false)}
        >
          {text.startOver}
        </button>
        {#if canResume}<span class="job-muted">{text.resumeHelp}</span>{/if}
      {/if}
    </div>
  {/if}
  {#if alternateOpen}
    <AlternateOutput {job} {api} {store} locked={locked || !!rerunState} close={closeAlternate} submitted={refresh} />
  {/if}
</article>

<style>
  .progress-facts {
    margin-top: 7px;
  }
  .job-card-actions {
    padding-top: 9px;
    border-top: 1px solid var(--c-border);
  }
</style>
