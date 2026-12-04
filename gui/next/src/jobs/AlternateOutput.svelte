<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ApiError, describe, estimate, lookupJob, newJobId, start, type Estimate } from "../tools/api.ts";
  import type { InputSchema, Params } from "../tools/schema.ts";
  import type { Job, JobsApi } from "./api.ts";
  import { recoveryLink } from "./details.ts";
  import { jobHref } from "./format.ts";
  import { alternateParams, diskShortfall } from "./recovery.ts";

  let { job, api, locked, close, submitted }: {
    job: Job; api: JobsApi; locked: boolean; close: () => void; submitted: () => void;
  } = $props();
  const scope = new AbortController();
  let original = $state<Job>();
  let schema = $state<InputSchema>();
  let folder = $state("");
  let plan = $state<Estimate>();
  let checked = $state<Params>();
  let error = $state("");
  let errorCode = $state("");
  let busy = $state(true);
  let pending = $state("");
  let retrySame = $state(false);
  let receipt = $state("");
  let field = $state<HTMLInputElement>();

  onMount(() => {
    void load();
    return () => scope.abort();
  });

  function showError(reason: unknown, fallback: string) {
    error = reason instanceof ApiError ? reason.message : fallback;
    errorCode = reason instanceof ApiError ? reason.code : "";
  }

  async function load() {
    error = "";
    busy = true;
    try {
      const saved = await api.parameters(job.id, scope.signal);
      const operation = await describe(job.op, scope.signal);
      if (saved.id !== job.id || saved.op !== job.op || !saved.params || operation.kind !== "job" ||
          operation.destructive || !operation.params.properties.outdir) {
        error = "This server did not provide settings that can be copied safely. Open the original tool to set up a new job.";
        return;
      }
      original = saved;
      schema = operation.params;
    } catch (reason) {
      showError(reason, "Couldn’t load the original settings. Try again.");
    } finally { busy = false; }
    await tick();
    field?.focus();
  }

  function resetCheck() {
    plan = undefined;
    checked = undefined;
    error = "";
    errorCode = "";
  }

  async function check(event: SubmitEvent) {
    event.preventDefault();
    if (!original || !schema || locked || busy || pending || receipt) return;
    resetCheck();
    const destination = folder.trim();
    if (destination === original.params?.outdir) {
      error = "Choose a different output folder.";
      return;
    }
    const parameters = alternateParams(original, schema, destination);
    if (!parameters) {
      error = "The original settings can’t be copied safely. Open the original tool to set up a new job.";
      return;
    }
    busy = true;
    try {
      plan = await estimate(job.op, parameters, scope.signal);
      if (plan.ready && !plan.diagnostics.some(({ code }) => diskShortfall(code))) checked = parameters;
    } catch (reason) {
      showError(reason, "Couldn’t check the output folder. Try again.");
    } finally { busy = false; }
  }

  function accepted(id: string) {
    pending = "";
    error = "";
    receipt = id;
    submitted();
  }

  async function findJob() {
    if (!pending || locked) return;
    busy = true;
    retrySame = false;
    try {
      const found = await lookupJob(pending, AbortSignal.timeout(20_000));
      if (found.id === pending && found.op === job.op) accepted(found.id);
      else error = "The server returned a different job. No new request was sent.";
    } catch (reason) {
      retrySame = reason instanceof ApiError && reason.code === "unknown_job";
      error = retrySame ? "The server hasn’t recorded this job. You can resend it using the same job ID."
        : "Couldn’t confirm the request. Find the submitted job before trying again.";
    } finally { busy = false; }
  }

  async function run() {
    if (!checked || busy || locked || receipt || (pending && !retrySame)) return;
    const id = pending || newJobId();
    busy = true;
    retrySame = false;
    error = "";
    try {
      const result = await start(job.op, checked, id, AbortSignal.timeout(20_000));
      if (result.id !== id) throw new Error("Unexpected job ID");
      accepted(result.id);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status < 500 && reason.code !== "job_id_in_use") {
        pending = "";
        checked = undefined;
        plan = undefined;
        showError(reason, "Couldn’t start a new job.");
      } else {
        pending = id;
        await findJob();
      }
    } finally { busy = false; }
  }
</script>

<form class="alternate" aria-label="Choose another output folder" onsubmit={check}>
  <p>Check a different folder before starting a new offline job. The original job and files stay where they are.</p>
  {#if original && schema}
    <label>
      Output folder
      <input type="text" required bind:this={field} bind:value={folder} oninput={resetCheck}
        disabled={locked || busy || !!pending || !!receipt} />
    </label>
    <p class="job-muted">Enter the full path of a folder the server is allowed to use.</p>
  {:else if busy}
    <p role="status">Loading the original job settings…</p>
  {/if}
  {#if plan}
    <p role="status">{checked ? "Preflight passed. The job still validates paths when it runs." : "Check the problems below before starting."}</p>
    {#if plan.diagnostics.length}
      <ul>
        {#each plan.diagnostics as diagnostic, index (index)}
          {@const link = recoveryLink(diagnostic.code, diagnostic.repair_op)}
          <li>{diagnostic.message}{#if link} <a href={link.href}>{link.label}</a>{/if}</li>
        {/each}
      </ul>
    {/if}
  {/if}
  {#if error}
    {@const link = recoveryLink(errorCode)}
    <p role="alert">{error}{#if link} <a href={link.href}>{link.label}</a>{/if}</p>
  {/if}
  <div class="job-row">
    {#if receipt}
      <a class="job-button" href={jobHref(receipt)}>View new job</a>
    {:else if pending}
      <button class="job-button" type="button" disabled={busy || locked} onclick={findJob}>Find submitted job</button>
      {#if retrySame}<button class="job-button" type="button" disabled={busy || locked} onclick={run}>Resend with the same job ID</button>{/if}
    {:else if original && schema}
      <button class="job-button" type="submit" disabled={busy || locked}>Check folder</button>
      {#if checked}<button class="job-button" type="button" disabled={busy || locked} onclick={run}>Start offline in this folder</button>{/if}
    {:else if !busy}
      <button class="job-button" type="button" disabled={locked} onclick={load}>Try again</button>
    {/if}
    <button class="job-button" type="button" disabled={busy || !!pending} onclick={close}>{receipt ? "Done" : "Close"}</button>
  </div>
</form>

<style>
  .alternate { display: grid; gap: 8px; border-top: 1px solid var(--c-border); padding-top: 10px; }
  label { display: grid; gap: 4px; font-weight: 600; }
  input {
    width: min(100%, 38rem);
    min-height: 34px;
    padding: 4px 8px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    font: inherit;
    font-weight: 400;
  }
  ul { margin: 0; padding-inline-start: 20px; }
</style>
