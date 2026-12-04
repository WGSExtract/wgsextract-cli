<script lang="ts">
  import { tick } from "svelte";
  import { active, jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "./api.ts";
  import { jobHref, time } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import ResultFiles from "./ResultFiles.svelte";
  import ResultProvenance from "./ResultProvenance.svelte";
  import { resultPerson, resultTitle } from "./result-details.ts";
  import { recoveryLink, toolHref } from "./details.ts";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobsText as text, statusLabel } from "./text.ts";
  import ConvertJob from "../guided/ConvertJob.svelte";
  import { moveOp, verifyOp } from "../guided/verification.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { readerHref } from "../tools/catalog.ts";
  import type { OpenViewer } from "../routes/access/viewer.ts";

  let { id, api, store, people, inventory, demo, onConversionChanged, onNewExport, openViewer }: {
    id: string; api: JobsApi; store: JobsStore; people: Person[]; inventory: GenomeFile[]; demo: boolean;
    onConversionChanged: (id: string) => void; onNewExport: (job: Job, source?: string, person?: Person) => void;
    openViewer?: OpenViewer;
  } = $props();
  let job = $state<Job>();
  let error = $state<"missing" | "other">();
  let request: AbortController | undefined;
  const diagnostic = $derived(job?.result?.error ?? job?.error);
  let source = $state<string>();
  const person = $derived(job ? resultPerson(job, people, inventory, source) : undefined);
  const exportRun = $derived(job?.op === "microarray");
  const newRun = $derived(exportRun ? `#dna-test${person ? `/${encodeURIComponent(person.id)}` : ""}`
    : job && toolHref(job.op));
  const savedReader = $derived(!__WGSE_REAL_PREVIEW__ && job?.status === "succeeded" && job.result
    ? readerHref(job.op, job.id) : undefined);
  const personHref = $derived(person && `#person/${encodeURIComponent(person.id)}`);
  const rerunState = $derived(store.rerunState(id));
  const alternatePending = $derived(store.alternateAttempts.has(id));
  let rerunButton = $state<HTMLButtonElement>();
  let rerunError = $state("");
  let recovery = $state<ReturnType<typeof recoveryLink>>();

  function load(target: string, reset = true) {
    request?.abort();
    const active = request = new AbortController();
    error = undefined;
    if (reset) job = undefined;
    void api.get(target, active.signal).then((value) => {
      if (!active.signal.aborted) job = value;
    }).catch((failure: unknown) => {
      if (!active.signal.aborted) {
        error = failure instanceof JobRequestError && failure.status === 404 ? "missing" : "other";
      }
    });
  }

  $effect(() => {
    load(id);
    return () => request?.abort();
  });

  $effect(() => {
    if (!job || !active(job) || error) return;
    const timer = setTimeout(() => load(id, false), 3000);
    return () => clearTimeout(timer);
  });

  async function rerun() {
    if (!job || active(job) || alternatePending || demo) return;
    const target = job.id;
    const reservation = store.reserveRerun(target);
    if (!reservation) return;
    const signal = request?.signal;
    rerunError = "";
    recovery = undefined;
    try {
      const next = await api.rerun(target, false);
      if (typeof next?.id !== "string" || !next.id || next.id === target) throw new Error("Missing rerun receipt");
      reservation.markAccepted(next.id);
      if (!signal?.aborted) location.hash = jobHref(next.id);
    } catch (failure) {
      if (jobMayHaveStarted(failure)) reservation.markUncertain();
      const code = failure instanceof JobRequestError ? failure.code : undefined;
      recovery = recoveryLink(code);
      rerunError = code === "path_not_allowed" ? text.pathIssue :
        code === "job_rerun_original_tool" ? text.downloadResumeHelp : text.actionError;
    } finally {
      reservation.release();
      await store.refresh();
    }
  }

  async function allowRerun() {
    if (alternatePending || !store.allowRerun(id)) return;
    rerunError = "";
    recovery = undefined;
    await tick();
    rerunButton?.focus();
  }
</script>

{#if job?.op === moveOp}
  <ConvertJob {id} onSuccess={onConversionChanged} />
{:else}
<div class="jobs-page result-page">
  <header class="heading">
    <div>
      <a class="back" href="#jobs">{text.back}</a>
      <h1>{job ? resultTitle(job, person) : text.result}</h1>
      {#if job}
        <p>{statusLabel[job.status]}{job.finished ? ` · ${time(job.finished, true)}` : ""}
          {#if exportRun && job.status === "succeeded"} · Saved locally{/if}</p>
        {#if personHref}<a class="person-return" href={personHref}>Back to {person?.name}</a>{/if}
      {/if}
    </div>
  </header>
  {#if error}
    <p role="alert">{error === "missing" ? text.resultMissing : text.resultError}</p>
    {#if error === "other"}<button type="button" class="job-button" onclick={() => load(id)}>{text.retry}</button>{/if}
  {:else if !job}
    <p role="status">{text.loading}</p>
  {:else}
    {#if active(job)}
      <p class="job-muted" role="status">Results appear here when the job finishes.</p>
    {:else if job.result}
      {#if savedReader}<p><a class="job-button" href={savedReader}>Open saved tool result</a></p>{/if}
      <ResultFiles {job} {api} {demo} {openViewer} bind:source />
      {#if job.result.warnings?.length}
        <section class="job-section">
          <h2>{text.warnings}</h2>
          <ul class="job-sheet job-list">
            {#each job.result.warnings as warning (warning)}
              <li>
                {warning.message ?? text.unknownDiagnostic}
                {#if warning.code}<code>{warning.code}</code>{/if}
              </li>
            {/each}
          </ul>
        </section>
      {/if}
    {:else}
      <p class="job-muted">{text.unavailableResult}</p>
    {/if}
    <section class="job-section">
      <h2>{text.outcome}</h2>
      {#if diagnostic}<p>{diagnostic.message ?? text.unknownDiagnostic} {#if diagnostic.code}<code>{diagnostic.code}</code>{/if}</p>{/if}
      {#if exportRun && typeof job.result?.metrics?.autosomal_called === "number"}
        <p class="job-muted">Autosomal markers called: {job.result.metrics.autosomal_called.toLocaleString()}</p>
      {/if}
      {#if job.result && !active(job)}<ResultProvenance {id} {api} />{/if}
      <JobLog {id} {api} />
      {#if job.rerun_of}<p><a href={jobHref(job.rerun_of)}>{text.previousJob}</a></p>{/if}
    </section>
    {#if !active(job) && job.lane !== "download" && job.op !== verifyOp}
      <div class="job-row result-actions">
        {#if newRun}
          <a class="job-button" href={newRun} onclick={() => { if (job && exportRun) onNewExport(job, source, person); }}>
            {exportRun ? "Make files for another site" : "Set up a new run"}
          </a>
        {/if}
        {#if !demo && job.kind !== "query" && job.op !== "ref/library-delete"}
          <button type="button" class="job-button" bind:this={rerunButton} disabled={!!rerunState || alternatePending}
            onclick={rerun}>{text.startOver}</button>
        {/if}
      </div>
      {#if rerunState === "sending"}<p role="status">{text.rerunSending}</p>
      {:else if rerunState === "accepted"}<p role="status">{text.rerunAccepted}</p>
      {:else if rerunState === "uncertain"}
        {#if store.canAllowRerun(id)}
          <div class="job-row">
            <button type="button" class="job-button" disabled={alternatePending} onclick={allowRerun}>{text.allowRerun}</button>
            <span class="job-muted">{text.allowRerunHelp}</span>
          </div>
        {:else}<p role="status">{text.rerunWaiting}</p>{/if}
      {:else if alternatePending}<p role="status">Check the alternate output attempt in <a href="#jobs">Jobs</a> before running again.</p>
      {:else if rerunError}<p role="alert">{rerunError} {#if recovery}<a href={recovery.href}>{recovery.label}</a>{/if}</p>{/if}
    {/if}
  {/if}
</div>
{/if}

<style>
  .result-page { max-width: 760px; }
  .person-return { display: inline-block; margin-top: 5px; font-size: 13px; }
  .result-actions { border-top: 1px solid var(--c-border); padding-top: 14px; }
</style>
