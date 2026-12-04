<script lang="ts">
  import { tick } from "svelte";
  import { WifiOff } from "@lucide/svelte";
  import type { Person } from "../library.ts";
  import { groupJobs, jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "./api.ts";
  import { jobPeople, jobTitle, recoveryLink } from "./details.ts";
  import type { DownloadConsent as Consent } from "./consent.ts";
  import DownloadConsent from "./DownloadConsent.svelte";
  import { time } from "./format.ts";
  import JobCard from "./JobCard.svelte";
  import { statesText } from "./states.ts";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobsText as text } from "./text.ts";

  let { store, api, people, demo }: { store: JobsStore; api: JobsApi; people: Person[]; demo: boolean } = $props();
  const listed = $derived([...store.jobs.values()]);
  const groups = $derived(groupJobs(listed));
  const owners = $derived(jobPeople(people));
  const sections = $derived([
    { title: text.running, jobs: groups.running, empty: text.nothingRunning },
    { title: text.queued, jobs: groups.queued, empty: text.nothingQueued },
    { title: text.downloads, jobs: groups.downloads, empty: text.noDownloads, note: text.downloadsHelp },
    { title: text.attention, jobs: groups.attention, empty: text.nothingStopped },
    { title: text.history, jobs: groups.history, empty: text.noHistory, note: text.historyHelp },
  ]);
  const statusOnly = $derived(!demo && listed.length > 0 && listed.every((job) => job.output_count === undefined));
  let message = $state("");
  let actionFailed = $state(false);
  let actionCode = $state<string>();
  const actionLink = $derived(recoveryLink(actionCode));
  let busy = $state(false);
  let target = $state<Job>();
  let download = $state<{ job: Job; details: Consent }>();
  let confirmation: HTMLDialogElement;
  let keep: HTMLButtonElement;

  async function askStop(job: Job) {
    target = job;
    await tick();
    confirmation.showModal();
    keep.focus();
  }

  async function act(run: () => Promise<unknown>, success = "", job?: Job) {
    if (busy || store.disconnected || (job && store.alternateAttempts.has(job.id))) return;
    const reservation = job && !demo ? store.reserveRerun(job.id) : undefined;
    if (job && !demo && !reservation) return;
    busy = true;
    actionFailed = false;
    actionCode = undefined;
    message = "";
    try {
      if (demo) {
        message = text.actionDemo;
        return;
      }
      const result = await run();
      if (reservation) {
        if (!result || typeof result !== "object" || !("id" in result) || typeof result.id !== "string" ||
            !result.id || result.id === job?.id) throw new Error("Missing rerun receipt");
        reservation.markAccepted(result.id);
      }
      message = success;
    } catch (error) {
      if (job && error instanceof JobRequestError && error.consent) {
        download = { job, details: error.consent };
        return;
      }
      actionFailed = true;
      actionCode = error instanceof JobRequestError ? error.code : undefined;
      if (reservation && jobMayHaveStarted(error)) reservation.markUncertain();
      message = actionCode === "path_not_allowed" ? text.pathIssue
        : actionCode === "job_rerun_original_tool" ? text.downloadResumeHelp
        : error instanceof JobRequestError && error.status === 503 && actionCode === "job_server_unavailable"
          ? text.actionUnavailable
        : text.actionError;
    } finally {
      reservation?.release();
      if (!demo && !download) await store.refresh();
      busy = false;
    }
  }

  function confirmStop() {
    const job = target;
    confirmation.close();
    if (job) void act(() => api.cancel(job.id));
  }

  function confirmDownload(approval: string) {
    const job = download?.job;
    download = undefined;
    if (job) void act(() => api.rerun(job.id, true, approval), text.queuedNew, job);
  }

  function titleFor(job: Job) {
    return jobTitle(job, owners.get(job.id));
  }
</script>

<div class="jobs-page">
  <header class="heading">
    <div>
      <h1>{text.jobs}</h1>
      <p>{text.intro} {text.stopHelp}</p>
    </div>
    <a class="job-button review-states" href="#states">{statesText.link}</a>
  </header>
  {#if store.loading}
    <p role="status">{text.loading}</p>
  {:else}
    {#if store.disconnected}
      <div class="job-notice" role="status">
        <WifiOff size={17} aria-hidden="true" />
        <div>
          <strong>{store.updated ? text.disconnected : text.unavailable}</strong>
          {#if store.updated}<p>{text.staleAt(time(store.updated))}</p>{/if}
        </div>
        <button type="button" class="job-button" onclick={store.connect}>{text.retry}</button>
      </div>
    {:else if statusOnly}
      <p class="job-notice" role="status">{text.oldServer}</p>
    {/if}
    {#if message}
      <p class="job-notice" role={actionFailed ? "alert" : "status"}>
        {message}
        {#if actionLink}<a class="job-button" href={actionLink.href}>{actionLink.label}</a>{/if}
      </p>
    {/if}
    {#if !store.disconnected || store.updated}
      {#if !listed.length}
        <div class="job-empty">
          <h2>{text.empty}</h2>
          <p>{text.emptyHelp}</p>
        </div>
      {:else}
        {#each sections as section (section.title)}
          <section class="job-section" aria-label={section.title}>
            <h2>{section.title}</h2>
            {#if section.note}<p class="job-muted">{section.note}</p>{/if}
            {#if section.jobs?.length}
              <div class="job-sheet">
                {#each section.jobs as job (job.id)}
                  <JobCard {job} title={titleFor(job)} progress={store.progress(job)} steps={store.steps(job)} {api} {demo} {store}
                    stale={store.disconnected} locked={busy || store.disconnected}
                    rerunLocked={busy || store.disconnected || statusOnly}
                    refresh={() => void store.refresh()} stop={() => void askStop(job)}
                    rerun={(resume) => void act(() => api.rerun(job.id, resume), text.queuedNew, job)} />
                {/each}
              </div>
            {:else if section.empty}
              <p class="job-muted">{section.empty}</p>
            {/if}
          </section>
        {/each}
      {/if}
    {/if}
  {/if}
</div>

<dialog class="job-dialog" aria-labelledby="job-stop-title" bind:this={confirmation} onclose={() => { target = undefined; }}>
  <h2 id="job-stop-title">{text.stopTitle(target ? titleFor(target) : "")}</h2>
  <p>{target?.lane === "download" ? text.stopDownloadCopy : text.stopCopy}</p>
  <div class="job-row job-dialog-actions">
    <button class="job-button" type="button" bind:this={keep} onclick={() => confirmation.close()}>{text.keepRunning}</button>
    <button class="job-button job-confirm-stop" type="button" disabled={store.disconnected} onclick={confirmStop}>{text.confirmStop}</button>
  </div>
</dialog>

{#if download}
  <DownloadConsent consent={download.details} dismiss={() => { download = undefined; }} accept={confirmDownload} />
{/if}

<style>
  .review-states { white-space: nowrap; }
</style>
