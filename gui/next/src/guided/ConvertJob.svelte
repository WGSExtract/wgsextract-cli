<script lang="ts">
  import { message } from "../locale.ts";
  import { statusText, watchConversion } from "./convert-jobs.ts";
  import { readJobLog } from "./operations.ts";
  import { knownNoMove, moveOp, parseFollowUp, removalSummary, type FollowUpJob } from "./verification.ts";
  import { followUpError, verificationText as copy } from "./verification-copy.ts";
  import RecoveryReceipt from "./RecoveryReceipt.svelte";
  import { text } from "../strings.ts";
  import { taskHref } from "../tasks/routes.ts";
  import "./guided.css";

  let { id, onSuccess }: { id: string; onSuccess: (id: string) => void } = $props();
  let status = $state("");
  let error = $state("");
  let retry = $state(0);
  let move = $state<FollowUpJob>();
  const receipt = $derived(removalSummary(move));
  let log = $state<string>();
  let logError = $state(false);
  let logLoading = $state(false);
  let logRequest: AbortController | undefined;

  $effect(() => {
    const jobId = id;
    if (retry < 0) return;
    error = "";
    status = "";
    move = undefined;
    log = undefined;
    logError = false;
    logLoading = false;
    const stop = watchConversion(
      jobId,
      (value, snapshot) => {
        status = statusText(value);
        if (snapshot.op === moveOp) move = parseFollowUp(snapshot);
        if (value === "succeeded") onSuccess(jobId);
      },
      (missing) => {
        error = missing
          ? message("next.ui.guided.convertJob.this-job-isn-t-available-here")
          : message("next.ui.guided.convertJob.couldn-t-read-the-job-status");
      }
    );
    return () => {
      stop();
      logRequest?.abort();
    };
  });

  async function loadLog() {
    const controller = new AbortController();
    logRequest?.abort();
    logRequest = controller;
    logLoading = true;
    logError = false;
    try {
      const value = await readJobLog(id, AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)]));
      if (!controller.signal.aborted) log = value;
    } catch {
      if (!controller.signal.aborted) logError = true;
    } finally {
      if (!controller.signal.aborted) logLoading = false;
    }
  }
</script>

<p>{message("next.ui.guided.convertJob.job")} {id}</p>
{#if error}
  <p role="alert">{error}</p>
  <button
    type="button"
    onclick={() => {
      retry += 1;
    }}
  >
    {message("next.ui.guided.convertJob.try-again")}
  </button>
{:else}
  <p role="status">{status || message("next.ui.guided.convertJob.reading-job-status")}</p>
{/if}
{#if move}
  {#if receipt}
    <RecoveryReceipt source={receipt.source} recovery={receipt.recovery} succeeded={move.status === "succeeded"} />
  {:else if move.status === "interrupted" || move.status === "cancelled"}
    <p role="alert">{copy.unknownMove}</p>
  {:else if move.status === "succeeded" || move.status === "failed"}
    <p role="alert">
      {knownNoMove(move) && move.error === "source_removal_failed" ? copy.notMoved : followUpError(moveOp, move.error)}
    </p>
  {/if}
  <button type="button" class="guided-button" disabled={logLoading} onclick={loadLog}>
    {logLoading
      ? message("next.ui.guided.convertJob.reading-log")
      : message("next.ui.guided.convertJob.read-move-job-log")}
  </button>
  {#if logError}<p role="alert">{message("next.ui.guided.convertJob.couldn-t-read-the-move-job")}</p>{/if}
  {#if log !== undefined}<pre>{log || message("next.ui.guided.convertJob.the-move-job-log-is-empty")}</pre>{/if}
{:else}
  <p>{message("next.ui.guided.convertJob.full-job-details-aren-t-available")}</p>
{/if}
<a class="back" href={taskHref("convert")}>{text.convert}</a>

<style>
  pre {
    margin: 8px 0 10px;
    max-block-size: 16rem;
    overflow: auto;
    padding: 10px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    background: var(--c-surface-2);
    color: var(--c-text);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
