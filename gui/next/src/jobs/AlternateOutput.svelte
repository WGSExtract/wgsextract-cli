<script lang="ts">
  import { onMount } from "svelte";
  import { newJobId, type Estimate } from "../tools/api.ts";
  import { jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "./api.ts";
  import { recoveryLink } from "./details.ts";
  import { jobHref } from "./format.ts";
  import { diskShortfall } from "./recovery.ts";
  import type { AlternateAttempt, JobsStore } from "./store.svelte.ts";

  let { job, api, store, locked, close, submitted }: {
    job: Job; api: JobsApi; store: JobsStore; locked: boolean; close: () => void; submitted: () => void;
  } = $props();
  const scope = new AbortController();
  const attempt = $derived(store.alternateAttempts.get(job.id));
  let folder = $state("");
  let plan = $state<Estimate>();
  let checked = $state("");
  let error = $state("");
  let errorCode = $state("");
  let checking = $state(false);
  const busy = $derived(checking || attempt?.status === "sending" || attempt?.status === "finding");
  let field: HTMLInputElement;

  onMount(() => {
    if (!attempt) field.focus();
    return () => scope.abort();
  });

  function showError(reason: unknown, fallback: string) {
    error = reason instanceof JobRequestError ? reason.message : fallback;
    errorCode = reason instanceof JobRequestError ? reason.code ?? "" : "";
  }

  function resetCheck() {
    plan = undefined;
    checked = "";
    error = "";
    errorCode = "";
  }

  async function check(event: SubmitEvent) {
    event.preventDefault();
    if (locked || busy || attempt) return;
    resetCheck();
    const destination = folder;
    checking = true;
    try {
      plan = await api.checkAlternate(job.id, destination, AbortSignal.any([scope.signal, AbortSignal.timeout(20_000)]));
      if (plan.ready && !plan.diagnostics.some(({ code }) => diskShortfall(code))) checked = destination;
    } catch (reason) {
      showError(reason, "Couldn’t check the output folder. Try again.");
    } finally { checking = false; }
  }

  function accepted(parent: string, current: AlternateAttempt) {
    store.alternateAttempts.set(parent, { ...current, status: "accepted", error: undefined });
    submitted();
  }

  async function findJob(parent: string, op: string, current: AlternateAttempt) {
    store.alternateAttempts.set(parent, { ...current, status: "finding", error: undefined });
    try {
      const found = await api.get(current.id, AbortSignal.timeout(20_000));
      if (found.id === current.id && found.op === op) accepted(parent, current);
      else store.alternateAttempts.set(parent, { ...current, status: "pending", error: "The server returned a different job. No new request was sent." });
    } catch (reason) {
      const missing = reason instanceof JobRequestError && reason.code === "unknown_job";
      store.alternateAttempts.set(parent, {
        ...current, status: missing ? "resend" : "pending",
        error: missing ? "The server hasn’t recorded this job. You can resend it using the same job ID."
          : "Couldn’t confirm the request. Find the submitted job before trying again.",
      });
    }
  }

  async function run() {
    const parent = job.id;
    const op = job.op;
    const previous = store.alternateAttempts.get(parent);
    if (busy || locked || (previous ? previous.status !== "resend" : !checked)) return;
    const current: AlternateAttempt = { id: previous?.id ?? newJobId(), folder: previous?.folder ?? checked, status: "sending" };
    store.alternateAttempts.set(parent, current);
    error = "";
    try {
      const result = await api.startAlternate(parent, current.folder, current.id);
      if (result.id !== current.id) throw new Error("Unexpected job ID");
      accepted(parent, current);
    } catch (reason) {
      if (!previous && !jobMayHaveStarted(reason)) {
        store.alternateAttempts.delete(parent);
        resetCheck();
        showError(reason, "Couldn’t start a new job.");
      } else {
        await findJob(parent, op, current);
      }
    }
  }

  function closePanel() {
    store.alternateAttempts.delete(job.id);
    close();
  }
</script>

<form class="alternate" aria-label="Choose another output folder" onsubmit={check}>
  <p>Check a different folder before starting a new offline job. The original job and files stay where they are.</p>
  <label>
    Output folder
    <input type="text" required bind:this={field} value={attempt?.folder ?? folder} oninput={(event) => {
      folder = event.currentTarget.value;
      resetCheck();
    }} disabled={locked || busy || !!attempt} />
  </label>
  <p class="job-muted">Enter the full path of an empty or new folder the server is allowed to use.</p>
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
  {#if attempt?.error}<p role="alert">{attempt.error}</p>{/if}
  {#if attempt?.status === "sending"}<p role="status">Starting job…</p>{/if}
  {#if attempt?.status === "finding"}<p role="status">Looking for the submitted job…</p>{/if}
  <div class="job-row">
    {#if attempt?.status === "accepted"}
      <a class="job-button" href={jobHref(attempt.id)}>View new job</a>
    {:else if attempt}
      <button class="job-button" type="button" disabled={busy || locked}
        onclick={() => attempt && findJob(job.id, job.op, attempt)}>Find submitted job</button>
      {#if attempt.status === "resend"}<button class="job-button" type="button" disabled={busy || locked} onclick={run}>Resend with the same job ID</button>{/if}
    {:else}
      <button class="job-button" type="submit" disabled={busy || locked}>Check folder</button>
      {#if checked}<button class="job-button" type="button" disabled={busy || locked} onclick={run}>Start offline in this folder</button>{/if}
    {/if}
    <button class="job-button" type="button" disabled={busy || (!!attempt && attempt.status !== "accepted")}
      onclick={closePanel}>{attempt?.status === "accepted" ? "Done" : "Close"}</button>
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
