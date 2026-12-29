<script lang="ts">
  import { readSelectionWarning } from "../routes/library/read-diagnostics.ts";
  import { pollWhileVisible } from "../poll-visible.ts";
  import { message, plural } from "../locale.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import { lineageKindForOp } from "../../../app/shared/lineage-links.ts";
  import LineageExternalLinks from "../components/LineageExternalLinks.svelte";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import { historicYResultNotice, yResultForceNote } from "../sample-sex.ts";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import { tick } from "svelte";
  import StateEmpty from "../components/StateEmpty.svelte";
  import StateLoading from "../components/StateLoading.svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import OnlineOnlyDialog from "../components/OnlineOnlyDialog.svelte";
  import {
    describeJobActionError,
    formatJobErrorSummary,
    formatTechnicalMeta,
    type JobActionErrorInfo,
  } from "./action-errors.ts";
  import {
    active,
    jobMayHaveStarted,
    JobRequestError,
    onlineOnlyName,
    type Job,
    type JobsApi,
    type OnlineOnlyApproval,
    type SavedSource,
  } from "./api.ts";
  import { bytes, duration, jobHref, time, transferRate } from "./format.ts";
  import { taskHref } from "../tasks/routes.ts";
  import { currentRoute, navigate } from "../router.ts";
  import JobLog from "./JobLog.svelte";
  import JobCommand from "./JobCommand.svelte";
  import JobFailure from "./JobFailure.svelte";
  import JobIdentity from "./JobIdentity.svelte";
  import JobSubline from "./JobSubline.svelte";
  import DownloadConsent from "./DownloadConsent.svelte";
  import type { DownloadConsent as Consent } from "./consent.ts";
  import { canRerun, canReviewDownload, needsPublicData } from "./recovery.ts";
  import ResultFiles from "./ResultFiles.svelte";
  import HirisPlexCoverage from "../guided/HirisPlexCoverage.svelte";
  import HirisPlexDisclosure from "../guided/HirisPlexDisclosure.svelte";
  import { hirisplexOp } from "../guided/hirisplex-s.ts";
  import ResultFindingTracks from "./ResultFindingTracks.svelte";
  import ResultOutcome from "./ResultOutcome.svelte";
  import ResultProvenance from "./ResultProvenance.svelte";
  import StepTimeline from "./StepTimeline.svelte";
  import { resultPerson, resultTitle } from "./result-details.ts";
  import { numberReported, recoveryLink, savedRecipeSelector, savedRecipeSlug, toolHref } from "./details.ts";
  import type { JobsStore } from "./store.svelte.ts";
  import { inputLabel, jobSubjects, subjectTitle } from "./subjects.ts";
  import { jobsText as text, statusLabel } from "./text.ts";
  import ConvertJob from "../guided/ConvertJob.svelte";
  import { moveOp, verifyOp } from "../guided/verification.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { readerHref, resultReader } from "../tools/result-readers.ts";
  import type { OpenViewer } from "../routes/access/viewer.ts";
  import { copyUsageText } from "../working-copies.ts";
  import JobCoverage from "../coverage/JobCoverage.svelte";
  import JobRelatedness from "./JobRelatedness.svelte";
  import JobSharedDna from "./JobSharedDna.svelte";
  import { sharedDnaOp } from "./shared-dna.ts";
  import { isCoverageOp } from "../coverage/model.ts";

  let {
    id,
    api,
    store,
    people,
    inventory,
    demo,
    onConversionChanged,
    onNewExport,
    openViewer,
    workingCopyLabels,
  }: {
    id: string;
    api: JobsApi;
    store: JobsStore;
    people: Person[];
    inventory: GenomeFile[];
    demo: boolean;
    onConversionChanged: (id: string) => void;
    onNewExport: (job: Job, source?: string, person?: Person) => void;
    openViewer?: OpenViewer;
    workingCopyLabels?: Record<string, string>;
  } = $props();
  const { remote } = desktopLocation();
  let job = $state<Job>();
  let error = $state<"missing" | "other">();
  let pollError = $state(false);
  let pollFailures = $state(0);
  let refreshJob = $state(0);
  let resetOnRefresh = true;
  let request: AbortController | undefined;
  let source = $state<SavedSource>();
  const sourceFile = $derived(inventory.find((file) => file.id === source?.id));
  const person = $derived(job ? resultPerson(job, people, inventory, source?.id) : undefined);
  const exportRun = $derived(job?.op === "microarray/make");
  const savedExport = $derived(exportRun && job?.status === "succeeded");
  const subjectFor = $derived(jobSubjects(people, inventory));
  const subject = $derived(job && subjectFor(job));
  const headingPeople = $derived(savedExport ? (person ? [person] : []) : (subject?.people ?? []));
  const title = $derived(
    job && subject ? (savedExport ? resultTitle(job, person) : subjectTitle(job, subject)) : text.result
  );
  const inputs = $derived(inputLabel(subject?.paths ?? [], job?.batch_member));
  const recipeSlug = $derived(job && savedRecipeSlug(job));
  const recipeSelector = $derived(job && savedRecipeSelector(job));
  const newRun = $derived(
    exportRun ? taskHref("microarray", { person }) : job && toolHref(job.op, recipeSlug, recipeSelector)
  );
  const relatedness = $derived(!demo && !__WGSE_REAL_PREVIEW__ && job && resultReader(job.op)?.relatedness);
  const savedReader = $derived(
    !__WGSE_REAL_PREVIEW__ && !relatedness && job?.status === "succeeded" && job.result
      ? readerHref(job.op, job.id, recipeSlug, recipeSelector)
      : undefined
  );
  const kitCount = $derived(
    job?.result?.outputs?.filter(({ role }) => role === "combined_kit" || role === "vendor_kit").length ?? 0
  );
  const rerunState = $derived(store.rerunState(id));
  const progress = $derived(job && store.progress(job));
  const transferSummary = $derived.by(() => {
    if (job?.status !== "running" || !progress) return "";
    const stale = store.disconnected || pollError;
    const parts: string[] = [];
    if (numberReported(progress.bytes_done)) {
      parts.push(
        text.transferred(
          bytes(progress.bytes_done),
          numberReported(progress.bytes_total) ? bytes(progress.bytes_total) : undefined
        )
      );
    }
    if (!stale && numberReported(progress.bytes_per_second) && progress.bytes_per_second > 0) {
      parts.push(transferRate(progress.bytes_per_second));
    }
    if (!stale && numberReported(progress.eta_s)) {
      parts.push(text.estimate(duration(progress.eta_s), progress.fraction_scope === "job"));
    }
    return parts.join(" · ");
  });
  const copySummary = $derived(
    workingCopyLabels && copyUsageText(workingCopyLabels, progress?.working_copy ?? job?.working_copy)
  );
  const alternatePending = $derived(store.alternateAttempts.has(id));
  const failedOrInterrupted = $derived(job?.status === "failed" || job?.status === "interrupted");
  const openLogRequested = $derived.by(() => {
    void currentRoute();
    return typeof location !== "undefined" && location.hash === "#log";
  });
  const autoOpenLog = $derived(failedOrInterrupted || openLogRequested);
  const jobErrorSummary = $derived(job ? formatJobErrorSummary(job) : undefined);
  let logSection = $state<HTMLDivElement>();
  let scrolledToLogForId = $state<string>();
  let rerunButton = $state<HTMLButtonElement>();
  let reviewButton = $state<HTMLButtonElement>();
  let download = $state<{ id: string; details: Consent; onlineOnly?: OnlineOnlyApproval }>();
  let onlineOnly = $state<{
    review: boolean;
    approval?: string;
    name: string;
    references: string[];
    digest?: string;
    changed: boolean;
  }>();
  let onlineDialog = $state<HTMLDialogElement>();
  let rerunError = $state<JobActionErrorInfo>();
  let reusePending = $state(false);
  let reuseError = $state<JobActionErrorInfo>();
  let recovery = $state<ReturnType<typeof recoveryLink>>();

  function load(target: string, reset = true) {
    request?.abort();
    const activeRequest = (request = new AbortController());
    if (reset) {
      error = undefined;
      pollError = false;
      pollFailures = 0;
      job = undefined;
    }
    return api
      .get(target, activeRequest.signal)
      .then((value) => {
        if (!activeRequest.signal.aborted) {
          job = value;
          error = undefined;
          pollError = false;
          pollFailures = 0;
        }
      })
      .catch((failure: unknown) => {
        if (activeRequest.signal.aborted) return;
        const missing = failure instanceof JobRequestError && failure.status === 404;
        if (!missing && !reset && job) {
          // Keep the last known running job snapshot and <JobLog> mounted across transient poll failures.
          pollError = true;
          pollFailures += 1;
          return;
        }
        pollError = false;
        pollFailures = 0;
        error = missing ? "missing" : "other";
      });
  }

  const targetId = $derived(id);
  let loadedJobId: string | undefined;

  $effect(() => {
    const jobId = targetId;
    void refreshJob;
    let first = true;
    const reset = jobId !== loadedJobId || resetOnRefresh;
    loadedJobId = jobId;
    const stop = pollWhileVisible(async () => {
      await load(jobId, first && reset);
      first = false;
      if (!job || !active(job) || error) return null;
      return pollFailures > 0 ? Math.min(30_000, 5_000 * 2 ** (pollFailures - 1)) : 3_000;
    }, 3_000);
    return () => {
      stop();
      request?.abort();
    };
  });

  function retryLoad(reset = true) {
    resetOnRefresh = reset;
    refreshJob += 1;
  }

  $effect(() => {
    if (!openLogRequested || !job || scrolledToLogForId === job.id) return;
    scrolledToLogForId = job.id;
    void tick().then(() => {
      scrollIntoScrollParent(logSection, { behavior: "smooth", block: "nearest" });
    });
  });

  async function reuseSource(event: MouseEvent, href: string) {
    if (
      !job ||
      !source ||
      !exportRun ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    event.preventDefault();
    const signal = request?.signal;
    if (!signal || signal.aborted || reusePending) return;
    const savedJob = job;
    reusePending = true;
    reuseError = undefined;
    try {
      const { path } = await api.reuseSource(savedJob.id, source.receipt, signal);
      if (!signal.aborted) {
        onNewExport(savedJob, path, person);
        navigate(href);
      }
    } catch (failure) {
      if (!signal.aborted) {
        reuseError = describeJobActionError(failure, {
          fallback: message("next.ui.jobs.jobResult.couldn-t-reuse-the-saved-input"),
          preferFallbackTitle: true,
        });
      }
    } finally {
      reusePending = false;
    }
  }

  async function rerun(review = false, approval?: string, approvedOnlineOnly?: OnlineOnlyApproval) {
    if (!job || active(job) || alternatePending || demo) return;
    const target = job.id;
    const reservation = store.reserveRerun(target);
    if (!reservation) return;
    const signal = request?.signal;
    rerunError = undefined;
    recovery = undefined;
    onlineOnly = undefined;
    try {
      const next = await api.rerun(target, false, approval, review, approvedOnlineOnly);
      if (typeof next?.id !== "string" || !next.id || next.id === target) throw new Error("Missing rerun receipt");
      reservation.markAccepted(next.id);
      if (!signal?.aborted) navigate(jobHref(next.id));
    } catch (failure) {
      if (review && !signal?.aborted && failure instanceof JobRequestError && failure.consent) {
        download = { id: target, details: failure.consent, onlineOnly: approvedOnlineOnly };
        return;
      }
      if (
        !signal?.aborted &&
        failure instanceof JobRequestError &&
        failure.status === 409 &&
        failure.code === "file_online_only"
      ) {
        onlineOnly = {
          review,
          approval,
          name: onlineOnlyName(failure.message, inputs || title, failure.onlineOnly?.files),
          references: failure.onlineOnly?.references ?? [],
          digest: failure.onlineOnly?.digest,
          changed: Boolean(approvedOnlineOnly?.digest),
        };
        await tick();
        onlineDialog?.showModal();
        return;
      }
      if (jobMayHaveStarted(failure)) reservation.markUncertain();
      const info = describeJobActionError(failure, { fallback: text.actionError });
      recovery = recoveryLink(info.code);
      rerunError = info;
    } finally {
      reservation.release();
      if (!onlineOnly) await store.refresh().catch(() => undefined);
    }
  }

  async function allowRerun() {
    if (alternatePending || !store.allowRerun(id)) return;
    rerunError = undefined;
    recovery = undefined;
    await tick();
    (reviewButton ?? rerunButton)?.focus();
  }
</script>

{#snippet rerunErrorDetails()}
  {#if rerunError}
    {#if rerunError.detail}<p class="action-error-detail">{rerunError.detail}</p>{/if}
    {@const technical = formatTechnicalMeta(rerunError)}
    {#if technical}
      <details class="action-error-technical">
        <summary>{message("next.jobs.failure.technical")}</summary>
        <p><code>{technical}</code></p>
      </details>
    {/if}
  {/if}
{/snippet}

{#snippet reuseErrorDetails()}
  {#if reuseError}
    {#if reuseError.detail}<p class="action-error-detail">{reuseError.detail}</p>{/if}
    {@const technical = formatTechnicalMeta(reuseError)}
    {#if technical}
      <details class="action-error-technical">
        <summary>{message("next.jobs.failure.technical")}</summary>
        <p><code>{technical}</code></p>
      </details>
    {/if}
  {/if}
{/snippet}

{#snippet resultHeading()}
  <header class="heading">
    <div>
      <div class="job-row">
        {#if job && headingPeople.length}
          <JobIdentity people={headingPeople} download={job.lane === "download"} op={job.op} />
        {/if}
        <h1>{title}</h1>
      </div>
      {#if job}
        <JobSubline
          {job}
          {inputs}
          paths={subject?.paths}
          person={headingPeople[0]?.name}
          parent={job.rerun_of ? store.jobs.get(job.rerun_of) : undefined}
        />
      {/if}
      {#if subject?.paths.length}
        <details class="result-inputs job-muted">
          <summary>{message("next.jobs.inputPaths")}</summary>
          <ul>
            {#each subject.paths as path (path)}<li>{path}</li>{/each}
          </ul>
        </details>
      {/if}
      {#if job}
        {#if exportRun && job.status === "succeeded" && kitCount}
          <p>
            {plural({ one: "next.jobs.microarraySaved.one", other: "next.jobs.microarraySaved.other" }, kitCount)}
            {message("next.ui.jobs.jobResult.see-below-which-format-each-file")}
          </p>
        {:else if job.op !== moveOp || remote()}
          {@const headingTimestamp = [job.finished, job.started, job.created].find((entry) =>
            Boolean(entry && Number.isFinite(Date.parse(entry)))
          )}
          <p>
            {statusLabel[job.status]}{headingTimestamp ? " · " : ""}{#if headingTimestamp}<time
                datetime={headingTimestamp}
              >
                {time(headingTimestamp, true)}
              </time>{/if}
          </p>
          {#if transferSummary}<p class="job-muted">{transferSummary}</p>{/if}
        {/if}
      {/if}
    </div>
  </header>
{/snippet}

{#if job?.op === moveOp && !remote()}
  <div class="jobs-page result-page">
    {@render resultHeading()}
    <ConvertJob {id} onSuccess={onConversionChanged} />
  </div>
{:else}
  <div class="jobs-page result-page">
    {@render resultHeading()}
    {#if error === "missing"}
      <StateEmpty title={text.resultMissing}>
        {#snippet actions()}<a class="job-button" href="/next/jobs">
            {message("next.ui.jobs.jobResult.open-jobs")}
          </a>{/snippet}
      </StateEmpty>
    {:else if error}
      <StateNotice kind="failed" title={text.resultError} announce="status">
        {#snippet actions()}<button type="button" class="job-button" onclick={() => retryLoad()}>
            {text.retry}
          </button>{/snippet}
      </StateNotice>
    {:else if !job}
      <StateLoading label={message("next.ui.jobs.jobResult.loading-result")} />
    {:else}
      {#if !active(job) && (job.status === "failed" || job.status === "interrupted" || job.error || job.result?.error)}
        <JobFailure
          {job}
          review={!demo && !remote() && job.kind !== "query" ? () => rerun(true) : undefined}
          reviewDisabled={!!rerunState || alternatePending}
          bind:reviewButton
        />
      {/if}
      {#if active(job)}
        <StateNotice
          kind={store.disconnected || pollError ? "delayed" : "info"}
          title={store.disconnected
            ? text.disconnected
            : pollError
              ? text.resultError
              : message("next.ui.jobs.jobResult.results-appear-here-when-the-job")}
        >
          {#snippet actions()}
            {#if pollError}
              <button type="button" class="job-button" onclick={() => retryLoad(false)}>
                {text.retry}
              </button>
            {/if}
            <a class="job-button" href="/next/jobs">
              {message("next.ui.jobs.jobResult.open-jobs")}
            </a>
          {/snippet}
        </StateNotice>
      {:else if job.result}
        {#if relatedness && job.status === "succeeded"}
          {#key id}<JobRelatedness {job} {api} {people} />{/key}
        {/if}
        {#if !demo && !remote() && !__WGSE_REAL_PREVIEW__ && job.status === "succeeded" && job.op === sharedDnaOp}
          {#key id}<JobSharedDna {job} {api} {people} />{/key}
        {/if}
        {#if !demo && !remote() && !__WGSE_REAL_PREVIEW__ && job.status === "succeeded" && isCoverageOp(job.op)}
          {#key id}<JobCoverage {id} {api} {job} />{/key}
        {/if}
        {#if job.status === "succeeded" && lineageKindForOp(job.op) === "y" && typeof job.result.metrics?.haplogroup === "string"}
          {@const historic = historicYResultNotice(job, person, sourceFile)}
          <section class="job-section" aria-label={message("next.ui.jobs.jobResult.saved-y-haplogroup")}>
            <h2>{message("next.ui.jobs.jobResult.saved-y-haplogroup")}</h2>
            {#if historic}<p>{historic}</p>{/if}
            <YHaplogroup
              value={job.result.metrics.haplogroup}
              note={yResultForceNote(job)}
              metrics={job.result.metrics}
              mode="inline"
            />
            <LineageExternalLinks op={job.op} metrics={job.result.metrics} details={job.result.details} />
          </section>
        {:else if job.status === "succeeded" && lineageKindForOp(job.op) === "mt" && typeof job.result.metrics?.haplogroup === "string" && job.result.metrics.haplogroup.trim()}
          <section class="job-section" aria-label={message("next.ui.jobs.jobResult.saved-mt-haplogroup")}>
            <h2>{message("next.ui.jobs.jobResult.saved-mt-haplogroup")}</h2>
            <p><strong class="lineage-mt"><bdi>{job.result.metrics.haplogroup}</bdi></strong></p>
            <LineageExternalLinks op={job.op} metrics={job.result.metrics} details={job.result.details} />
          </section>
        {/if}
        {#if savedReader}<p>
            <a class="job-button" href={savedReader}>{message("next.ui.jobs.jobResult.open-saved-tool-result")}</a>
          </p>{/if}
        {#if job.status === "succeeded" && job.op === hirisplexOp}
          <HirisPlexCoverage result={job.result} />
          <HirisPlexDisclosure />
        {/if}
        <ResultFiles {job} {api} {demo} {openViewer} bind:source />
        {#if openViewer && job.status === "succeeded"}
          <ResultFindingTracks {job} open={openViewer} />
        {/if}
        {#if job.result.warnings?.length}
          <section class="job-section">
            <h2>{text.warnings}</h2>
            <ul class="job-sheet job-list">
              {#each job.result.warnings as warning (warning)}
                <li>
                  {readSelectionWarning(warning) ?? text.unknownDiagnostic}
                  {#if warning.code}<code>{warning.code}</code>{/if}
                </li>
              {/each}
            </ul>
          </section>
        {/if}
      {:else}
        <StateNotice kind="info" title={text.unavailableResult} />
      {/if}
      {#if !active(job)}
        <ResultOutcome
          {job}
          sourceName={source?.name}
          {sourceFile}
          showStatusTime={!!(exportRun && job.status === "succeeded" && kitCount)}
        />
      {/if}
      <section class="job-section result-details" aria-label={message("next.ui.jobs.jobResult.details")}>
        {#if copySummary}<p>{copySummary}</p>{/if}
        {#if active(job) && progress?.stage === "working_copy" && !progress.working_copy && workingCopyLabels}
          <p role="status">{workingCopyLabels.copying}</p>
        {/if}
        {#if store.steps(job).length && !active(job)}
          <details class="job-log">
            <summary>{message("next.ui.jobs.jobResult.reported-steps")}</summary>
            <StepTimeline steps={store.steps(job)} {title} />
          </details>
        {/if}
        {#if job.result && !active(job) && !remote()}<ResultProvenance {id} {api} />{/if}
        {#if job.invocation}{#key id}<JobCommand invocation={job.invocation} />{/key}{/if}
        <div id="log" bind:this={logSection}>
          {#key id}
            <JobLog
              {id}
              {api}
              running={active(job)}
              defaultOpen={autoOpenLog}
              showCommand={autoOpenLog && !job.invocation}
              command={job.invocation?.command}
              errorSummary={jobErrorSummary}
            />
          {/key}
        </div>
      </section>
      {#if !active(job) && job.lane !== "download" && job.op !== verifyOp && !remote()}
        <div class="job-row result-actions">
          {#if newRun}
            <a
              class="ui-button"
              href={newRun}
              aria-disabled={reusePending || undefined}
              aria-busy={reusePending || undefined}
              onclick={(event) => reuseSource(event, newRun)}
            >
              {exportRun && job.status === "succeeded" && kitCount
                ? message("next.context.otherExport")
                : message("next.context.setupNewRun")}
            </a>
          {/if}
          {#if !demo && job.kind !== "query" && canRerun(job)}
            {#if !needsPublicData(job) || !canReviewDownload(job)}<button
                type="button"
                class="ui-button"
                data-kind="quiet"
                bind:this={rerunButton}
                disabled={!!rerunState || alternatePending}
                onclick={() => rerun()}
              >
                {needsPublicData(job) ? message("next.jobs.retryAfterDownload") : text.startOver}
              </button>{/if}
          {/if}
        </div>
        {#if reuseError}
          {@const reuseTechnical = formatTechnicalMeta(reuseError)}
          <StateNotice
            kind="failed"
            title={reuseError.title}
            announce="alert"
            description={reuseError.detail || reuseTechnical ? reuseErrorDetails : undefined}
          >
            {#snippet actions()}
              {#if reuseError?.recoverable === "reload"}
                <button type="button" class="job-button" onclick={() => window.location.reload()}>
                  {text.actionReload}
                </button>
              {/if}
              <a class="job-button" href={taskHref("microarray")}>
                {message("next.ui.jobs.jobResult.choose-an-input")}
              </a>
              <button
                type="button"
                class="job-button"
                onclick={() => {
                  reuseError = undefined;
                }}
              >
                {text.actionDismiss}
              </button>
            {/snippet}
          </StateNotice>
        {/if}
        {#if rerunState === "sending"}<p role="status">{text.rerunSending}</p>
        {:else if rerunState === "accepted"}<p role="status">{text.rerunAccepted}</p>
        {:else if rerunState === "uncertain"}
          {#if store.canAllowRerun(id)}
            <div class="job-row">
              <button type="button" class="job-button" disabled={alternatePending} onclick={allowRerun}>
                {text.allowRerun}
              </button>
              <span class="job-muted">{text.allowRerunHelp}</span>
            </div>
          {:else}<p role="status">{text.rerunWaiting}</p>{/if}
        {:else if alternatePending}<p role="status">
            {message("next.ui.jobs.jobResult.check-the-alternate-output-attempt-in")}
            <a href="/next/jobs">{message("next.ui.jobs.jobResult.jobs")}</a>
            {message("next.ui.jobs.jobResult.before-running-again")}
          </p>
        {/if}
        {#if rerunError && rerunState !== "sending" && rerunState !== "accepted"}
          {@const rerunTechnical = formatTechnicalMeta(rerunError)}
          <StateNotice
            kind="failed"
            title={rerunError.title}
            announce="alert"
            description={rerunError.detail || rerunTechnical ? rerunErrorDetails : undefined}
          >
            {#snippet actions()}
              {#if rerunError?.recoverable === "reload"}
                <button type="button" class="job-button" onclick={() => window.location.reload()}>
                  {text.actionReload}
                </button>
              {/if}
              {#if recovery}
                <a class="job-button" href={recovery.href}>{recovery.label}</a>
              {:else if rerunError?.recoverable === "settings"}
                <a class="job-button" href="/next/settings">{text.openSettings}</a>
              {/if}
              <button
                type="button"
                class="job-button"
                onclick={() => {
                  rerunError = undefined;
                  recovery = undefined;
                }}
              >
                {text.actionDismiss}
              </button>
            {/snippet}
          </StateNotice>
        {/if}
      {/if}
      <footer class="job-muted result-footer">
        <samp>{message("next.jobs.receiptIdentity", { id: job.id, operation: job.op })}</samp>
      </footer>
    {/if}
  </div>
{/if}

{#if download?.id === id}
  <DownloadConsent
    consent={download.details}
    analysis
    dismiss={() => {
      download = undefined;
    }}
    accept={(approval: string) => {
      const approvedOnlineOnly = download?.onlineOnly;
      download = undefined;
      void rerun(true, approval, approvedOnlineOnly);
    }}
  />
{/if}

<OnlineOnlyDialog
  bind:dialog={onlineDialog}
  name={onlineOnly?.name ?? ""}
  references={onlineOnly?.references}
  changed={onlineOnly?.changed}
  confirm={() => {
    const request = onlineOnly;
    onlineOnly = undefined;
    if (request) void rerun(request.review, request.approval, { digest: request.digest });
  }}
/>

<style>
  .result-inputs summary {
    cursor: pointer;
    width: fit-content;
  }
  .result-inputs ul {
    margin-block: 4px;
    padding-inline-start: 1.25rem;
  }
  .result-details {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
  }
  .result-footer {
    margin-block-start: 14px;
  }
  .action-error-detail {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .action-error-technical {
    margin-top: 4px;
  }
  .action-error-technical summary {
    cursor: pointer;
    width: fit-content;
  }
  .action-error-technical p {
    margin: 4px 0 0;
  }
</style>
