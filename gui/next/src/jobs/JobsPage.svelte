<script lang="ts">
  import { message as uiText, plural } from "../locale.ts";
  import { tick } from "svelte";
  import { SvelteSet } from "svelte/reactivity";
  import { ChevronRight } from "@lucide/svelte";
  import StateEmpty from "../components/StateEmpty.svelte";
  import StateLoading from "../components/StateLoading.svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import OnlineOnlyDialog from "../components/OnlineOnlyDialog.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { describeJobActionError, formatTechnicalMeta, type JobActionErrorInfo } from "./action-errors.ts";
  import {
    backgroundJobs,
    groupJobs,
    jobMayHaveStarted,
    JobRequestError,
    onlineOnlyName,
    userJobs,
    type HistoryRemovalRequest,
    type Job,
    type JobsApi,
    type OnlineOnlyApproval,
  } from "./api.ts";
  import { recoveryLink } from "./details.ts";
  import type { DownloadConsent as Consent } from "./consent.ts";
  import DownloadConsent from "./DownloadConsent.svelte";
  import HistoryRemoveDialog from "./HistoryRemoveDialog.svelte";
  import { jobHref, jobTimestamp, time } from "./format.ts";
  import { plainFailure } from "./failure-advice.ts";
  import JobCard from "./JobCard.svelte";
  import JobIdentity from "./JobIdentity.svelte";
  import { canResumeDownload } from "./recovery.ts";
  import JobSubline from "./JobSubline.svelte";
  import QueueCard from "./QueueCard.svelte";
  import { statesText } from "./states.ts";
  import type { JobsStore } from "./store.svelte.ts";
  import { inputLabel, inputNames, jobLabel, jobSubjects, subjectTitle } from "./subjects.ts";
  import { jobsText as text, statusLabel } from "./text.ts";

  let {
    store,
    api,
    people,
    inventory,
    demo,
  }: {
    store: JobsStore;
    api: JobsApi;
    people: Person[];
    inventory: GenomeFile[];
    demo: boolean;
  } = $props();
  const listed = $derived(userJobs(store.jobs.values()));
  const probes = $derived(backgroundJobs(store.jobs.values()));
  const groups = $derived(groupJobs(listed, store.dismissed));
  const subjectFor = $derived(jobSubjects(people, inventory));
  const nameFor = $derived(inputNames(listed.flatMap((job) => subjectFor(job).paths)));
  const sections = $derived([
    { title: text.running, jobs: groups.running, empty: text.nothingRunning },
    { title: text.queued, jobs: groups.queued, empty: text.nothingQueued },
    { title: text.downloads, jobs: groups.downloads, empty: text.noDownloads, note: text.downloadsHelp },
    { title: text.attention, jobs: groups.attention, empty: text.nothingStopped },
  ]);
  const historyPreviewSize = 5;
  const historyBatchSize = 50;
  const { installed, remote } = desktopLocation();
  const canRemoveHistory = $derived(!demo && installed && !remote());
  let historyLimit = $state(historyPreviewSize);
  let moreHistoryButton = $state<HTMLButtonElement>();
  let fewerHistoryButton = $state<HTMLButtonElement>();
  let showBackground = $state(false);
  const openedRecovery = new SvelteSet<string>();
  const selectedHistory = new SvelteSet<string>();
  const history = $derived(groups.history.slice(0, historyLimit));
  const nextHistoryCount = $derived(Math.min(historyBatchSize, groups.history.length - history.length));
  const visibleHistoryIds = $derived(history.map((job) => job.id));
  const selectedIds = $derived(visibleHistoryIds.filter((id) => selectedHistory.has(id)));
  const allVisibleSelected = $derived(visibleHistoryIds.length > 0 && selectedIds.length === visibleHistoryIds.length);
  const someVisibleSelected = $derived(selectedIds.length > 0 && selectedIds.length < visibleHistoryIds.length);
  const retries = $derived(new Map(listed.flatMap((job) => (job.rerun_of ? [[job.rerun_of, job.id] as const] : []))));
  const statusOnly = $derived(!demo && listed.length > 0 && listed.every((job) => job.output_count === undefined));
  type ActionNotice = { kind: "info"; title: string } | ({ kind: "failed"; jobId?: string } & JobActionErrorInfo);
  let actionNotice = $state<ActionNotice>();
  const actionLink = $derived(actionNotice?.kind === "failed" ? recoveryLink(actionNotice.code) : undefined);
  let busy = $state(false);
  let reconnecting = $state(false);
  let target = $state<Job>();
  let download = $state<{ job: Job; details: Consent; review: boolean; onlineOnly?: OnlineOnlyApproval }>();
  let onlineOnly = $state<{
    job: Job;
    resume: boolean;
    approval?: string;
    review: boolean;
    name: string;
    references: string[];
    digest?: string;
    changed: boolean;
  }>();
  let onlineDialog = $state<HTMLDialogElement>();
  let historyRemoval = $state<HistoryRemovalRequest>();
  let confirmation: HTMLDialogElement;
  let keep: HTMLButtonElement;
  let historyConfirmation = $state<HTMLDialogElement>();
  let keepHistoryButton = $state<HTMLButtonElement>();
  let historyOpener: HTMLButtonElement | undefined;
  let jobsHeading = $state<HTMLHeadingElement>();
  let historyHeading = $state<HTMLHeadingElement>();

  async function askStop(job: Job) {
    target = job;
    await tick();
    confirmation.showModal();
    keep.focus();
  }

  async function act(
    run: () => Promise<unknown>,
    success = "",
    job?: Job,
    options?: { resume: boolean; approval?: string; review: boolean; onlineOnly?: OnlineOnlyApproval },
    meta?: { targetJobId?: string; actionLabel?: string }
  ) {
    if (busy || store.disconnected || (job && store.alternateAttempts.has(job.id))) return;
    const reservation = job && !demo ? store.reserveRerun(job.id) : undefined;
    if (job && !demo && !reservation) return;
    busy = true;
    actionNotice = undefined;
    onlineOnly = undefined;
    try {
      if (demo) {
        actionNotice = { kind: "info", title: text.actionDemo };
        return;
      }
      const result = await run();
      if (reservation) {
        if (
          !result ||
          typeof result !== "object" ||
          !("id" in result) ||
          typeof result.id !== "string" ||
          !result.id ||
          result.id === job?.id
        )
          throw new Error("Missing rerun receipt");
        reservation.markAccepted(result.id);
      }
      if (success) actionNotice = { kind: "info", title: success };
    } catch (error) {
      if (job && error instanceof JobRequestError && error.consent) {
        download = {
          job,
          details: error.consent,
          review: options?.review ?? false,
          onlineOnly: options?.onlineOnly,
        };
        return;
      }
      if (
        job &&
        options &&
        error instanceof JobRequestError &&
        error.status === 409 &&
        error.code === "file_online_only"
      ) {
        onlineOnly = {
          job,
          resume: options.resume,
          approval: options.approval,
          review: options.review,
          name: onlineOnlyName(error.message, titleFor(job), error.onlineOnly?.files),
          references: error.onlineOnly?.references ?? [],
          digest: error.onlineOnly?.digest,
          changed: Boolean(options.onlineOnly?.digest),
        };
        await tick();
        onlineDialog?.showModal();
        return;
      }
      if (reservation && jobMayHaveStarted(error)) reservation.markUncertain();
      const info = describeJobActionError(error, {
        fallback: text.actionError,
        actionLabel: meta?.actionLabel,
      });
      const targetId = job?.id ?? meta?.targetJobId;
      actionNotice = {
        kind: "failed",
        ...info,
        jobId:
          info.status === 404 || info.code === "unknown_job" || info.code === "job_not_found" ? undefined : targetId,
      };
    } finally {
      reservation?.release();
      try {
        if (!demo && !download && !onlineOnly) await store.refresh();
      } finally {
        busy = false;
      }
    }
  }

  function confirmStop() {
    const job = target;
    confirmation.close();
    if (job) void act(() => api.cancel(job.id), "", undefined, undefined, { targetJobId: job.id });
  }

  function confirmDownload(approval: string) {
    const request = download;
    download = undefined;
    if (request) {
      const { job, review, onlineOnly } = request;
      const resume = !review;
      void act(() => api.rerun(job.id, resume, approval, review, onlineOnly), text.queuedNew, job, {
        resume,
        approval,
        review,
        onlineOnly,
      });
    }
  }

  function confirmOnlineOnly() {
    const request = onlineOnly;
    onlineOnly = undefined;
    if (request) {
      const { job, resume, approval, review, digest } = request;
      // Approves only the files the dialog listed; a changed list is refused and shown again.
      const onlineOnly = { digest };
      void act(() => api.rerun(job.id, resume, approval, review, onlineOnly), text.queuedNew, job, {
        resume,
        approval,
        review,
        onlineOnly,
      });
    }
  }

  async function dismiss(job: Job) {
    if (busy) return;
    busy = true;
    actionNotice = undefined;
    try {
      await store.dismiss(job.id, demo);
      actionNotice = { kind: "info", title: uiText("next.jobs.dismissedNotice") };
      await tick();
      document.getElementById("job-attention-heading")?.focus();
    } catch (error) {
      const info = describeJobActionError(error, { fallback: uiText("next.jobs.dismissFailed") });
      actionNotice = {
        kind: "failed",
        ...info,
        jobId: info.status === 404 || info.code === "unknown_job" || info.code === "job_not_found" ? undefined : job.id,
      };
    } finally {
      busy = false;
    }
  }

  function titleFor(job: Job) {
    return subjectTitle(job, subjectFor(job));
  }

  function blockerFor(job: Job) {
    const blocker = job.queue?.blocking_job && store.jobs.get(job.queue.blocking_job);
    if (!blocker || blocker.status !== "running") return;
    return jobLabel(titleFor(blocker), inputLabel(subjectFor(blocker).paths, blocker.batch_member, nameFor));
  }

  async function expandHistory() {
    historyLimit =
      groups.history.length - history.length <= historyBatchSize ? Infinity : history.length + historyBatchSize;
    await tick();
    if (!moreHistoryButton?.isConnected) fewerHistoryButton?.focus();
  }

  async function collapseHistory() {
    historyLimit = historyPreviewSize;
    await tick();
    moreHistoryButton?.focus();
  }

  function toggleHistorySelection(id: string, checked: boolean) {
    if (checked) selectedHistory.add(id);
    else selectedHistory.delete(id);
  }

  function toggleSelectAllHistory(checked: boolean) {
    if (checked) {
      for (const id of visibleHistoryIds) selectedHistory.add(id);
    } else {
      for (const id of visibleHistoryIds) selectedHistory.delete(id);
    }
  }

  async function askRemoveHistory(
    ids: string[],
    mode: "single" | "selected" | "all",
    event: MouseEvent,
    title?: string
  ) {
    if (!canRemoveHistory || busy || store.disconnected || !ids.length) return;
    historyOpener = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined;
    historyRemoval = { mode, ids: [...ids], title };
    await tick();
    historyConfirmation?.showModal();
    keepHistoryButton?.focus();
  }

  function restoreHistoryFocus(opener: HTMLButtonElement | undefined) {
    // A pending removal may finish after navigation, even in a new Jobs instance.
    if (!jobsHeading?.isConnected) return;
    if (opener?.isConnected && !opener.disabled) opener.focus();
    else (historyHeading?.isConnected ? historyHeading : jobsHeading).focus();
  }

  function closeHistoryRemoval(restoreFocus = true) {
    if (historyConfirmation?.open) historyConfirmation.close();
    historyRemoval = undefined;
    if (restoreFocus) restoreHistoryFocus(historyOpener);
    historyOpener = undefined;
  }

  async function confirmRemoveHistory() {
    const request = historyRemoval;
    if (!request || !canRemoveHistory || busy || store.disconnected) return;
    let ids = request.ids;
    if (request.mode === "all") {
      // Clear narrows its captured set; explicit choices keep their original IDs.
      const currentHistoryIds = new SvelteSet(groups.history.map((job) => job.id));
      ids = ids.filter((id) => currentHistoryIds.has(id));
    }
    if (!ids.length) {
      closeHistoryRemoval();
      return;
    }
    const opener = historyOpener;
    closeHistoryRemoval(false);
    busy = true;
    actionNotice = undefined;
    try {
      const singleId = request.mode === "single" ? request.ids[0] : undefined;
      const result =
        singleId !== undefined ? await api.removeHistoryEntry(singleId) : await api.removeHistoryEntries(ids);
      for (const id of result.removed) {
        selectedHistory.delete(id);
        openedRecovery.delete(id);
        store.dismissed.delete(id);
      }
      actionNotice = { kind: "info", title: text.historyRemoved(result.removed.length) };
    } catch (error) {
      const info = describeJobActionError(error, { fallback: text.removeHistoryFailed });
      const singleId = request.mode === "single" ? request.ids[0] : undefined;
      actionNotice = {
        kind: "failed",
        ...info,
        jobId:
          info.status === 404 || info.code === "unknown_job" || info.code === "job_not_found" ? undefined : singleId,
      };
    } finally {
      try {
        await store.refresh();
      } finally {
        busy = false;
      }
      await tick();
      restoreHistoryFocus(opener);
    }
  }

  async function reconnect() {
    reconnecting = true;
    try {
      await store.connect();
    } finally {
      reconnecting = false;
    }
  }
</script>

{#snippet actionNoticeDetails()}
  {#if actionNotice?.kind === "failed"}
    {#if actionNotice.detail}<p class="action-error-detail">{actionNotice.detail}</p>{/if}
    {@const technical = formatTechnicalMeta(actionNotice)}
    {#if technical}
      <details class="action-error-technical">
        <summary>{uiText("next.jobs.failure.technical")}</summary>
        <p><code>{technical}</code></p>
      </details>
    {/if}
  {/if}
{/snippet}

{#snippet workCard(job: Job, inAttention = false, showTime = true)}
  {@const subject = subjectFor(job)}
  <JobCard
    {job}
    {subject}
    inputs={inputLabel(subject.paths, job.batch_member, nameFor)}
    title={titleFor(job)}
    progress={store.progress(job)}
    steps={store.steps(job)}
    {api}
    {demo}
    {store}
    stale={store.disconnected}
    {showTime}
    locked={busy || store.disconnected || remote()}
    rerunLocked={busy || store.disconnected || statusOnly || remote()}
    refresh={() => void store.refresh()}
    stop={() => void askStop(job)}
    dismiss={inAttention ? () => void dismiss(job) : undefined}
    rerun={(resume: boolean, review = false) =>
      void act(() => api.rerun(job.id, resume, undefined, review), text.queuedNew, job, { resume, review })}
  />
{/snippet}

<div class="jobs-page">
  <header class="heading">
    <div>
      <h1 id="jobs-heading" tabindex="-1" bind:this={jobsHeading}>{text.jobs}</h1>
      <p>
        {text.intro}
        {uiText("next.ui.jobs.jobsPage.use")} <strong>{text.stop}</strong>
        {uiText("next.ui.jobs.jobsPage.and-confirm-if-you-want-it")}
      </p>
    </div>
  </header>
  {#if store.loading}
    <StateLoading label={text.loading} />
  {:else}
    {#if store.disconnected}
      <StateNotice
        kind="delayed"
        title={store.updated ? text.disconnected : text.unavailable}
        announce="status"
        recovering={reconnecting}
      >
        {#snippet description()}
          {#if store.updated}{text.staleAt(time(store.updated))}{/if}
          {#if reconnecting}
            {uiText("next.ui.jobs.jobsPage.reconnecting")}{/if}
        {/snippet}
        {#snippet actions()}
          <button type="button" class="job-button" disabled={reconnecting} onclick={reconnect}>{text.retry}</button>
        {/snippet}
      </StateNotice>
    {:else if statusOnly}
      <p class="job-notice" role="status">{text.oldServer}</p>
    {/if}
    {#if actionNotice}
      {@const failedNotice = actionNotice.kind === "failed" ? actionNotice : undefined}
      {@const technical = failedNotice ? formatTechnicalMeta(failedNotice) : undefined}
      <StateNotice
        kind={actionNotice.kind}
        title={actionNotice.title}
        announce={failedNotice ? "alert" : "status"}
        description={failedNotice && (failedNotice.detail || technical) ? actionNoticeDetails : undefined}
      >
        {#snippet actions()}
          {#if failedNotice}
            {#if failedNotice.recoverable === "reload"}
              <button type="button" class="job-button" onclick={() => window.location.reload()}>
                {text.actionReload}
              </button>
            {/if}
            {#if actionLink}
              <a class="job-button" href={actionLink.href}>{actionLink.label}</a>
            {:else if failedNotice.recoverable === "settings"}
              <a class="job-button" href="/next/settings">{text.openSettings}</a>
            {/if}
            {#if failedNotice.jobId && !remote()}
              <a class="job-button" href={`${jobHref(failedNotice.jobId)}#log`}>{text.viewLog}</a>
            {/if}
          {/if}
          <button
            type="button"
            class="job-button"
            onclick={() => {
              actionNotice = undefined;
            }}
          >
            {text.actionDismiss}
          </button>
        {/snippet}
      </StateNotice>
    {/if}
    {#if !store.disconnected || store.updated}
      {#if !listed.length}
        <StateEmpty title={text.empty} description={text.emptyHelp} />
      {:else}
        {#each sections as section (section.title)}
          <section class="job-section" aria-label={section.title}>
            <h2 id={section.title === text.attention ? "job-attention-heading" : undefined} tabindex="-1">
              {section.title}
            </h2>
            {#if section.note}<p class="job-muted">{section.note}</p>{/if}
            {#if section.jobs?.length}
              <div class="sheet sheet-rows">
                {#each section.jobs as job (job.id)}
                  {#if job.status === "queued"}
                    {@const subject = subjectFor(job)}
                    <QueueCard
                      {job}
                      parent={job.rerun_of ? store.jobs.get(job.rerun_of) : undefined}
                      {subject}
                      inputs={inputLabel(subject.paths, job.batch_member, nameFor)}
                      title={titleFor(job)}
                      blocker={blockerFor(job)}
                      stale={store.disconnected}
                      locked={busy || store.disconnected || remote()}
                      stop={() => void askStop(job)}
                    />
                  {:else}
                    {@render workCard(job, section.title === text.attention)}
                  {/if}
                {/each}
              </div>
            {:else if section.empty}
              <p class="job-muted">{section.empty}</p>
            {/if}
          </section>
        {/each}
        <section class="job-section" aria-label={text.history}>
          <h2 id="job-history-heading" tabindex="-1" bind:this={historyHeading}>{text.history}</h2>
          <p class="job-muted">{text.historyHelp}</p>
          {#if groups.history.length}
            {#if canRemoveHistory}
              <div class="job-row history-toolbar">
                <label class="history-select-all">
                  <input
                    type="checkbox"
                    checked={allVisibleSelected}
                    indeterminate={someVisibleSelected}
                    disabled={busy || store.disconnected}
                    onchange={(event) => toggleSelectAllHistory(event.currentTarget.checked)}
                  />
                  <span>{text.selectAllHistory}</span>
                </label>
                <div class="job-row history-actions">
                  {#if selectedIds.length}
                    <button
                      type="button"
                      class="job-button"
                      disabled={busy || store.disconnected}
                      onclick={(event) => void askRemoveHistory(selectedIds, "selected", event)}
                    >
                      {text.removeSelected(selectedIds.length)}
                    </button>
                  {/if}
                  <button
                    type="button"
                    class="job-button"
                    disabled={busy || store.disconnected}
                    onclick={(event) =>
                      void askRemoveHistory(
                        groups.history.map((job) => job.id),
                        "all",
                        event
                      )}
                  >
                    {text.clearFinishedHistory}
                  </button>
                </div>
              </div>
            {/if}
            <ul id="job-history-list" class="sheet sheet-rows job-list">
              {#each history as job (job.id)}
                {@const retry = retries.get(job.id)}
                {@const action = job.status === "succeeded" ? text.viewResult : uiText("next.context.viewJob")}
                {@const subject = subjectFor(job)}
                {@const inputs = inputLabel(subject.paths, job.batch_member, nameFor)}
                {@const attentionJob = job.status === "failed" || job.status === "interrupted"}
                {@const timestamp = jobTimestamp(job)}
                <li class="sheet-row" data-job-id={job.id}>
                  {#if canRemoveHistory}
                    <input
                      type="checkbox"
                      class="history-check"
                      checked={selectedHistory.has(job.id)}
                      disabled={busy || store.disconnected}
                      aria-label={text.selectHistoryJob(titleFor(job))}
                      onchange={(event) => toggleHistorySelection(job.id, event.currentTarget.checked)}
                    />
                  {/if}
                  <JobIdentity people={subject.people} download={job.lane === "download"} op={job.op} />
                  <div class="sheet-row-main">
                    <strong>{titleFor(job)}</strong>
                    <JobSubline
                      {job}
                      {inputs}
                      paths={subject.paths}
                      person={subject.people[0]?.name}
                      parent={job.rerun_of ? store.jobs.get(job.rerun_of) : undefined}
                    />
                    <div class="job-muted">
                      {statusLabel[job.status]}{job.output_count ? ` · ${text.outputCount(job.output_count)}` : ""}
                      {job.warning_count ? ` · ${text.warningCount(job.warning_count)}` : ""}
                      {#if attentionJob && groups.resolved.has(job.id)}
                        · {uiText("next.jobs.resolved")}
                      {:else if attentionJob && store.dismissed.has(job.id)}
                        · {uiText("next.jobs.dismissed")}{/if}
                    </div>
                    {#if job.error?.message && !openedRecovery.has(job.id)}
                      <p class="job-muted history-diagnostic">
                        {plainFailure(job.error, job.failure, text.unknownDiagnostic)}
                      </p>
                    {/if}
                  </div>
                  {#if retry}<a class="job-button" href={jobHref(retry)}>
                      {uiText("next.ui.jobs.jobsPage.view-new-job")}
                    </a>{/if}
                  {#if timestamp}<time class="job-muted" datetime={timestamp}>
                      {time(timestamp, true)}
                    </time>{/if}
                  {#if canRemoveHistory}
                    <button
                      type="button"
                      class="job-button history-remove"
                      disabled={busy || store.disconnected}
                      aria-label={text.removeHistoryJob(titleFor(job))}
                      onclick={(event) => void askRemoveHistory([job.id], "single", event, titleFor(job))}
                    >
                      {text.removeFromHistory}
                    </button>
                  {/if}
                  <a
                    class="history-link"
                    href={jobHref(job.id)}
                    aria-label={`${action}: ${titleFor(job)}`}
                    title={action}
                  >
                    <ChevronRight size={16} aria-hidden="true" />
                  </a>
                  {#if job.status === "failed" || job.status === "interrupted" || canResumeDownload(job)}
                    <details
                      class="history-recovery"
                      open={openedRecovery.has(job.id)}
                      ontoggle={(event) => {
                        if (event.currentTarget.open) openedRecovery.add(job.id);
                        else openedRecovery.delete(job.id);
                      }}
                    >
                      <summary>{uiText("next.ui.jobs.jobsPage.recovery-options")}</summary>
                      {#if openedRecovery.has(job.id)}{@render workCard(job, false, false)}{/if}
                    </details>
                  {/if}
                </li>
              {/each}
            </ul>
            <p class="job-muted" role="status">
              {uiText("next.table.showingCount", { shown: history.length, total: groups.history.length })}
            </p>
            {#if groups.history.length > historyPreviewSize}
              <div class="job-row history-more">
                {#if nextHistoryCount > 0}
                  <button
                    type="button"
                    class="job-button"
                    bind:this={moreHistoryButton}
                    aria-controls="job-history-list"
                    onclick={() => void expandHistory()}
                  >
                    {plural(
                      { one: "next.jobs.historyOlder.one", other: "next.jobs.historyOlder.other" },
                      nextHistoryCount
                    )}
                  </button>
                {/if}
                {#if historyLimit > historyPreviewSize}
                  <button
                    type="button"
                    class="job-button"
                    bind:this={fewerHistoryButton}
                    aria-controls="job-history-list"
                    onclick={() => void collapseHistory()}
                  >
                    {uiText("next.jobs.historyFewer")}
                  </button>
                {/if}
              </div>
            {/if}
          {:else}<p class="job-muted">{text.noHistory}</p>{/if}
        </section>
      {/if}
      {#if probes.length}
        <div class="job-section background-checks-bar">
          <button
            type="button"
            class="job-button background-checks-toggle"
            aria-controls="job-background-list"
            aria-expanded={showBackground}
            onclick={() => {
              showBackground = !showBackground;
            }}
          >
            {showBackground ? text.hideBackgroundChecks : text.showBackgroundChecks(probes.length)}
          </button>
          {#if showBackground}
            <section class="background-checks-panel" aria-label={text.backgroundChecks}>
              <h2 id="job-background-heading" tabindex="-1">{text.backgroundChecks}</h2>
              <ul id="job-background-list" class="sheet sheet-rows job-list">
                {#each probes as job (job.id)}
                  {@const subject = subjectFor(job)}
                  {@const action = job.status === "succeeded" ? text.viewResult : uiText("next.context.viewJob")}
                  {@const timestamp = jobTimestamp(job)}
                  <li class="sheet-row" data-job-id={job.id}>
                    <JobIdentity people={subject.people} download={job.lane === "download"} op={job.op} />
                    <div class="sheet-row-main">
                      <strong>{titleFor(job)}</strong>
                      <div class="job-muted">{statusLabel[job.status]}</div>
                    </div>
                    {#if timestamp}
                      <time class="job-muted" datetime={timestamp}>
                        {time(timestamp, true)}
                      </time>
                    {/if}
                    <a
                      class="history-link"
                      href={jobHref(job.id)}
                      aria-label={`${action}: ${titleFor(job)}`}
                      title={action}
                    >
                      <ChevronRight size={16} aria-hidden="true" />
                    </a>
                  </li>
                {/each}
              </ul>
            </section>
          {/if}
        </div>
      {/if}
    {/if}
  {/if}
  <footer class="job-section job-muted"><a href="/next/states">{statesText.link}</a></footer>
</div>

<dialog
  class="job-dialog"
  aria-labelledby="job-stop-title"
  bind:this={confirmation}
  onclose={() => {
    target = undefined;
  }}
>
  <h2 id="job-stop-title">{text.stopTitle(target ? titleFor(target) : "")}</h2>
  <p>{target?.lane === "download" ? text.stopDownloadCopy : text.stopCopy}</p>
  <div class="job-row job-dialog-actions">
    <button class="job-button" type="button" bind:this={keep} onclick={() => confirmation.close()}>
      {text.keepRunning}
    </button>
    <button class="job-button job-confirm-stop" type="button" disabled={store.disconnected} onclick={confirmStop}>
      {text.confirmStop}
    </button>
  </div>
</dialog>

<HistoryRemoveDialog
  request={historyRemoval}
  bind:dialog={historyConfirmation}
  bind:keepButton={keepHistoryButton}
  disabled={busy || store.disconnected}
  cancel={() => closeHistoryRemoval()}
  confirm={() => void confirmRemoveHistory()}
/>

{#if download}
  <DownloadConsent
    consent={download.details}
    analysis={download.review}
    dismiss={() => {
      download = undefined;
    }}
    accept={confirmDownload}
  />
{/if}

<OnlineOnlyDialog
  bind:dialog={onlineDialog}
  name={onlineOnly?.name ?? ""}
  references={onlineOnly?.references}
  changed={onlineOnly?.changed}
  confirm={confirmOnlineOnly}
/>

<style>
  .history-toolbar {
    justify-content: space-between;
    margin-bottom: 10px;
  }
  .history-select-all {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
    cursor: pointer;
  }
  .history-actions {
    margin-inline-start: auto;
  }
  .history-check {
    margin: 0;
    flex: 0 0 auto;
  }
  .job-list li {
    flex-wrap: wrap;
    padding: 10px 16px;
  }
  .job-list .sheet-row-main {
    flex-basis: 12rem;
  }
  .history-link {
    display: grid;
    place-items: center;
    padding: 5px;
    border-radius: var(--v2-r);
    color: var(--c-text-2);
  }
  .history-link:hover {
    background: var(--c-surface-2);
  }
  .history-more {
    margin-top: 10px;
  }
  .history-recovery {
    flex-basis: 100%;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .history-recovery summary {
    cursor: pointer;
  }
  .history-diagnostic {
    margin: 3px 0 0;
  }
  .background-checks-toggle {
    color: var(--c-text-2);
  }
  .background-checks-panel {
    margin-block-start: var(--sp-3);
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
