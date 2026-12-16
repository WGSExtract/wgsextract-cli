<script lang="ts">
  import { message } from "../locale.ts";
  import { tick } from "svelte";
  import Status from "../components/Status.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import { formatJobErrorSummary } from "./action-errors.ts";
  import { fraction, type Job, type JobsApi, type Progress } from "./api.ts";
  import AlternateOutput from "./AlternateOutput.svelte";
  import { numberReported, stageLabel, type Step } from "./details.ts";
  import { bytes, duration, jobHref, percent, time, transferRate } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import JobFailure from "./JobFailure.svelte";
  import JobIdentity from "./JobIdentity.svelte";
  import JobSubline from "./JobSubline.svelte";
  import { canRedirect, canRerun, canResumeDownload, canReviewDownload, needsPublicData } from "./recovery.ts";
  import StepTimeline from "./StepTimeline.svelte";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobLabel, type JobSubject } from "./subjects.ts";
  import { jobsText as text, statusLabel } from "./text.ts";

  let {
    job,
    subject,
    title,
    inputs,
    progress,
    steps,
    api,
    store,
    locked,
    rerunLocked,
    stale,
    showTime = true,
    demo,
    stop,
    rerun,
    dismiss,
    refresh,
  }: {
    job: Job;
    subject: JobSubject;
    title: string;
    inputs: string;
    progress?: Progress;
    steps: readonly Step[];
    api: JobsApi;
    store: JobsStore;
    locked: boolean;
    rerunLocked: boolean;
    stale: boolean;
    showTime?: boolean;
    demo: boolean;
    stop: () => void;
    rerun: (resume: boolean, review?: boolean) => void;
    dismiss?: () => void;
    refresh: () => void;
  } = $props();
  const { remote } = desktopLocation();
  let alternate = $state(false);
  let logOpen = $state(false);
  let logSection = $state<HTMLDivElement>();
  const alternateAttempt = $derived(store.alternateAttempts.get(job.id));
  const alternateOpen = $derived(alternate || (!!alternateAttempt && !alternateAttempt.collapsed));
  const alternateStarted = $derived(alternateOpen || !!alternateAttempt);
  const rerunState = $derived(store.rerunState(job.id));
  const errorSummary = $derived(formatJobErrorSummary(job));
  let choose = $state<HTMLButtonElement>();
  let rerunAction = $state<HTMLButtonElement>();
  let reviewAction = $state<HTMLButtonElement>();
  const running = $derived(job.status === "running");
  const download = $derived(job.lane === "download");
  const stage = $derived(progress?.step ?? progress?.stage);
  const progressMessage = $derived(progress?.stage !== "start" ? progress?.message : undefined);
  const showsTimeline = $derived(steps.some((step) => !step.name.startsWith("tool:")) && !download);
  const value = $derived(fraction(progress));
  const canResume = $derived(job.status === "interrupted" && job.supports_step_resume);
  const measuredJob = $derived(progress?.fraction_scope === "job" ? value : undefined);
  const measuredStep = $derived(
    showsTimeline &&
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
      (reviewAction ?? rerunAction)?.focus();
    }
  }

  async function toggleLog() {
    logOpen = !logOpen;
    if (logOpen) {
      await tick();
      scrollIntoScrollParent(logSection, { behavior: "smooth", block: "nearest" });
    }
  }
</script>

<article class="job-card" aria-label={jobLabel(title, inputs)}>
  <div class="job-row">
    <JobIdentity people={subject.people} {download} op={job.op} />
    <div class="job-grow">
      <strong>{title}</strong>
      <JobSubline
        {job}
        {inputs}
        paths={subject.paths}
        person={subject.people[0]?.name}
        parent={job.rerun_of ? store.jobs.get(job.rerun_of) : undefined}
      />
    </div>
    <span class="job-row job-muted">
      {#if !running && showTime}
        {@const cardTimestamp = [job.finished, job.started, job.created].find((entry) =>
          Boolean(entry && Number.isFinite(Date.parse(entry)))
        )}
        {#if cardTimestamp}<time datetime={cardTimestamp}>{time(cardTimestamp, true)}</time>{/if}
      {/if}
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
  {#if showsTimeline}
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
        {#if !showsTimeline && !progressMessage && !numberReported(progress?.bytes_done)}
          <div class="job-row job-muted">
            <span>{(stage && stageLabel(stage)) ?? text.working}</span>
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
        {:else if progressMessage}
          <span>{progressMessage}</span>
        {/if}
        {#if running && !stale && numberReported(progress?.bytes_per_second) && progress.bytes_per_second > 0}
          <span>{transferRate(progress.bytes_per_second)}</span>
        {/if}
        {#if measuredStep === undefined && value !== undefined && progress?.fraction_scope !== "job"}
          <span>{text.stepPercent(percent(value))}</span>
        {/if}
        {#if job.started}<span>{text.started(time(job.started))}</span>{/if}
      </div>
    </div>
    <JobLog id={job.id} {api} {running} showCommand />
    <div class="job-row job-card-actions">
      <button type="button" class="job-button job-danger" disabled={locked || !!job.cancel_requested} onclick={stop}>
        {text.stop}
      </button>
      <a class="job-button" href={jobHref(job.id)}>{message("next.context.viewJob")}</a>
    </div>
  {:else}
    <JobFailure
      {job}
      inline
      review={!demo && !download ? () => rerun(false, true) : undefined}
      reviewDisabled={rerunLocked || alternateStarted || !!rerunState}
      bind:reviewButton={reviewAction}
    >
      {#snippet actions()}
        {#if !remote()}
          <button
            type="button"
            class="ui-button"
            data-size="small"
            aria-expanded={logOpen}
            onclick={() => void toggleLog()}
          >
            {logOpen ? text.hideLog : text.viewLog}
          </button>
        {/if}
      {/snippet}
    </JobFailure>
    <div bind:this={logSection}>
      <JobLog id={job.id} {api} showCommand bind:open={logOpen} {errorSummary} />
    </div>
    <div class="job-row job-card-actions">
      <a class="job-button" href={jobHref(job.id)}>{message("next.context.viewJob")}</a>
      {#if dismiss}
        <button type="button" class="job-button" disabled={locked} onclick={dismiss}>
          {message("next.jobs.dismissAttention")}
        </button>
      {/if}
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
      {:else if canRerun(job)}
        {#if canResume && !needsPublicData(job)}
          <button
            type="button"
            class="job-button"
            disabled={rerunLocked || alternateStarted}
            onclick={() => rerun(true)}
          >
            {text.resume}
          </button>
        {/if}
        {#if !needsPublicData(job) || !canReviewDownload(job)}
          <button
            type="button"
            class="job-button"
            bind:this={rerunAction}
            disabled={rerunLocked || alternateStarted}
            onclick={() => rerun(false)}
          >
            {needsPublicData(job) ? message("next.jobs.retryAfterDownload") : text.startOver}
          </button>
        {/if}
        {#if canResume && !needsPublicData(job)}<span class="job-muted">{text.resumeHelp}</span>{/if}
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
