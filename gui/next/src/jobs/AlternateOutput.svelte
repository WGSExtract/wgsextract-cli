<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount } from "svelte";
  import { newJobId, type Estimate } from "../tools/api.ts";
  import { jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "./api.ts";
  import { recoveryLink } from "./details.ts";
  import { jobHref } from "./format.ts";
  import { diskShortfall } from "./recovery.ts";
  import type { AlternateAttempt, JobsStore } from "./store.svelte.ts";

  let {
    job,
    api,
    store,
    locked,
    close,
    submitted,
  }: {
    job: Job;
    api: JobsApi;
    store: JobsStore;
    locked: boolean;
    close: () => void;
    submitted: () => void;
  } = $props();
  const scope = new AbortController();
  const attempt = $derived(store.alternateAttempts.get(job.id));
  const canEdit = $derived(!attempt || attempt.status === "refused");
  let folder = $state<string>();
  const destination = $derived((canEdit ? (folder ?? attempt?.folder) : attempt?.folder) ?? "");
  let plan = $state<Estimate>();
  let checked = $state("");
  let error = $state("");
  let errorCode = $state("");
  let checking = $state(false);
  const busy = $derived(checking || attempt?.status === "sending" || attempt?.status === "finding");
  let field = $state<HTMLInputElement>();

  onMount(() => {
    if (canEdit) field?.focus();
    return () => scope.abort();
  });

  function showError(reason: unknown, fallback: string) {
    error = reason instanceof JobRequestError ? reason.message : fallback;
    errorCode = reason instanceof JobRequestError ? (reason.code ?? "") : "";
  }

  function resetCheck() {
    plan = undefined;
    checked = "";
    error = "";
    errorCode = "";
  }

  async function validateFolder(parent: string, selected: string): Promise<boolean> {
    resetCheck();
    checking = true;
    try {
      const checkedPlan = await api.checkAlternate(parent, selected, scope.signal);
      if (scope.signal.aborted) return false;
      plan = checkedPlan;
      const ok = checkedPlan.ready && !checkedPlan.diagnostics.some(({ code }) => diskShortfall(code));
      if (ok) checked = selected;
      return ok;
    } catch (reason) {
      if (!scope.signal.aborted) showError(reason, message("next.ui.jobs.alternateOutput.couldnt-check-folder"));
      return false;
    } finally {
      checking = false;
    }
  }

  async function check(event: SubmitEvent) {
    event.preventDefault();
    if (locked || busy || !canEdit) return;
    await validateFolder(job.id, destination);
  }

  function accepted(parent: string, current: AlternateAttempt) {
    store.alternateAttempts.set(parent, { id: current.id, folder: current.folder, status: "accepted" });
    submitted();
  }

  function isAttempt(found: Job, parent: string, op: string, id: string) {
    return found.id === id && found.op === op && found.rerun_of === parent;
  }

  async function findJob(parent: string, op: string, current: AlternateAttempt) {
    store.alternateAttempts.set(parent, { ...current, collapsed: false, status: "finding", error: undefined });
    try {
      const found = await api.get(current.id, AbortSignal.timeout(20_000));
      if (isAttempt(found, parent, op, current.id)) accepted(parent, current);
      else
        store.alternateAttempts.set(parent, {
          ...current,
          status: "pending",
          error: message("next.ui.jobs.alternateOutput.found-a-different-job-instead"),
        });
    } catch (reason) {
      const missing = reason instanceof JobRequestError && reason.code === "unknown_job";
      if (current.status === "refused") {
        store.alternateAttempts.set(parent, { ...current, collapsed: false });
        if (!missing) showError(reason, message("next.ui.jobs.alternateOutput.couldnt-confirm-original"));
        return;
      }
      store.alternateAttempts.set(parent, {
        ...current,
        status: missing ? "resend" : "pending",
        error: missing
          ? message("next.ui.jobs.alternateOutput.this-job-wasn-t-recorded")
          : message("next.ui.jobs.alternateOutput.couldnt-confirm-request"),
      });
    }
  }

  async function run() {
    const parent = job.id;
    const op = job.op;
    const previous = store.alternateAttempts.get(parent);
    const resending = previous?.status === "resend";
    const selected = resending ? previous.folder : canEdit ? checked : "";
    if (busy || locked || !selected) return;
    if (resending) {
      if (!(await validateFolder(parent, selected))) return;
      if (locked || store.alternateAttempts.get(parent) !== previous) return;
    }
    const current: AlternateAttempt = { id: previous?.id ?? newJobId(), folder: selected, status: "sending" };
    store.alternateAttempts.set(parent, current);
    error = "";
    try {
      const result = await api.startAlternate(parent, current.folder, current.id);
      if (!isAttempt(result, parent, op, current.id)) throw new Error("Unexpected job receipt");
      accepted(parent, current);
    } catch (reason) {
      if (reason instanceof JobRequestError && !jobMayHaveStarted(reason)) {
        resetCheck();
        if (previous) {
          // A late first request could still win; only this ID may be reused.
          store.alternateAttempts.set(parent, {
            ...current,
            status: "refused",
            error: reason.message,
            errorCode: reason.code,
          });
        } else {
          store.alternateAttempts.delete(parent);
          showError(reason, message("next.ui.jobs.alternateOutput.couldnt-start"));
        }
      } else {
        await findJob(parent, op, current);
      }
    }
  }

  function closePanel() {
    if (attempt?.status === "refused") store.alternateAttempts.set(job.id, { ...attempt, collapsed: true });
    else store.alternateAttempts.delete(job.id);
    close();
  }
</script>

<form
  class="alternate"
  aria-label={message("next.ui.jobs.alternateOutput.choose-another-output-folder")}
  onsubmit={check}
>
  {#if attempt?.status !== "accepted"}
    <p>{message("next.ui.jobs.alternateOutput.check-a-different-folder-before-starting")}</p>
    <label>
      {message("next.ui.jobs.alternateOutput.output-folder")}
      <input
        type="text"
        required
        bind:this={field}
        value={destination}
        oninput={(event) => {
          folder = event.currentTarget.value;
          resetCheck();
        }}
        disabled={locked || busy || !canEdit}
      />
    </label>
    <p class="job-muted">{message("next.ui.jobs.alternateOutput.enter-the-full-path-of-an")}</p>
  {/if}
  {#if plan && attempt?.status !== "accepted"}
    <p role="status">
      {checked
        ? message("next.ui.jobs.alternateOutput.input-checks-passed-paths-are-checked")
        : message("next.ui.jobs.alternateOutput.check-problems-below")}
    </p>
    {#if plan.diagnostics.length}
      <ul>
        {#each plan.diagnostics as diagnostic, index (index)}
          {@const link = recoveryLink(diagnostic.code, diagnostic.repair_op)}
          <li>
            {diagnostic.message}{#if link}
              <a href={link.href}>{link.label}</a>{/if}
          </li>
        {/each}
      </ul>
    {/if}
  {/if}
  {#if error}
    {@const link = recoveryLink(errorCode)}
    <p role="alert">
      {error}{#if link}
        <a href={link.href}>{link.label}</a>{/if}
    </p>
  {/if}
  {#if attempt?.error && !error && !plan}
    {@const link = recoveryLink(attempt.errorCode)}
    <p role="alert">
      {attempt.error}{#if link}
        <a href={link.href}>{link.label}</a>{/if}
    </p>
  {/if}
  {#if attempt?.status === "refused"}
    <p class="job-muted">{message("next.ui.jobs.alternateOutput.check-another-folder-to-continue-the")}</p>
  {/if}
  {#if attempt?.status === "sending"}<p role="status">{message("next.ui.jobs.alternateOutput.starting-job")}</p>{/if}
  {#if attempt?.status === "finding"}<p role="status">
      {message("next.ui.jobs.alternateOutput.looking-for-the-submitted-job")}
    </p>{/if}
  <div class="job-row">
    {#if attempt?.status === "accepted"}
      <a class="job-button" href={jobHref(attempt.id)}>{message("next.ui.jobs.alternateOutput.view-new-job")}</a>
    {:else}
      {#if attempt}
        <button
          class="job-button"
          type="button"
          disabled={busy || locked}
          onclick={() => attempt && findJob(job.id, job.op, attempt)}
        >
          {message("next.ui.jobs.alternateOutput.find-submitted-job")}
        </button>
        {#if attempt.status === "resend"}<button
            class="job-button"
            type="button"
            disabled={busy || locked}
            onclick={run}
          >
            {message("next.ui.jobs.alternateOutput.resend-with-the-same-job-id")}
          </button>{/if}
      {/if}
      {#if canEdit}
        <button class="job-button" type="submit" disabled={busy || locked}>
          {message("next.ui.jobs.alternateOutput.check-folder")}
        </button>
        {#if checked}<button class="job-button" type="button" disabled={busy || locked} onclick={run}>
            {message("next.ui.jobs.alternateOutput.start-offline-in-this-folder")}
          </button>{/if}
      {/if}
    {/if}
    <button
      class="job-button"
      type="button"
      disabled={busy || (!canEdit && attempt?.status !== "accepted")}
      onclick={closePanel}
    >
      {attempt?.status === "accepted" ? message("next.ui.jobs.alternateOutput.done") : message("next.shell.close")}
    </button>
  </div>
</form>

<style>
  .alternate {
    display: grid;
    gap: 8px;
    border-top: 1px solid var(--c-border);
    padding-top: 10px;
  }
  label {
    display: grid;
    gap: 4px;
    font-weight: 600;
  }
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
  ul {
    margin: 0;
    padding-inline-start: 20px;
  }
</style>
