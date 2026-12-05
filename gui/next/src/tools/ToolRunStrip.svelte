<script lang="ts">
  import { onMount } from "svelte";
  import { fraction, type JobsApi } from "../jobs/api.ts";
  import { duration, elapsed, jobHref, percent } from "../jobs/format.ts";
  import { resultHeadline } from "../jobs/result-headline.ts";
  import JobLog from "../jobs/JobLog.svelte";
  import Status from "../components/Status.svelte";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { historicYResultNotice, yResultForceNote } from "../sample-sex.ts";
  import { lookupJob, type ToolJob } from "./api.ts";
  import { readerHref } from "./catalog.ts";

  let {
    id,
    op,
    output,
    api,
    again,
    edit,
    person,
    file,
  }: {
    id: string;
    op: string;
    output: string;
    api: JobsApi;
    again: () => void;
    edit: () => void;
    person?: Person;
    file?: GenomeFile;
  } = $props();
  const scope = new AbortController();
  let current = $state<ToolJob>();
  let now = $state(Date.now());
  let unavailable = $state(false);
  let stopping = $state(false);
  let stopError = $state("");
  let showLog = $state(false);
  let confirm: HTMLDialogElement;
  let timer: ReturnType<typeof setTimeout>;
  const running = $derived(current?.status === "running");
  const active = $derived(current?.status === "queued" || running || current?.status === "cancelling");
  const timeRunning = $derived(current && elapsed(current.started, current.finished ?? now));
  const measured = $derived(fraction(current?.progress));
  const summaryOutput = $derived(resultHeadline(current) ?? output);
  const yCall = $derived(op === "lineage/y-haplogroup" ? current?.result?.metrics?.haplogroup : undefined);
  const historic = $derived(current && historicYResultNotice(current, person, file));
  const forceNote = $derived(yResultForceNote(current));
  const shortReason = $derived(current?.error?.message?.split(/\r?\n/)[0].slice(0, 180) || "");
  const stopped = $derived(current?.status === "cancelled");
  const interrupted = $derived(current?.status === "interrupted");
  const savedSeconds = $derived(current?.result?.provenance?.elapsed_s);
  const finishedTime = $derived(
    current?.finished && timeRunning
      ? timeRunning
      : typeof savedSeconds === "number" && Number.isFinite(savedSeconds) && savedSeconds >= 0
        ? duration(savedSeconds)
        : undefined
  );
  async function load() {
    clearTimeout(timer);
    try {
      const result = await lookupJob(id, scope.signal);
      if (scope.signal.aborted) return;
      if (result.id !== id || result.op !== op) {
        unavailable = true;
        return;
      }
      current = result;
      unavailable = false;
      if (["queued", "running", "cancelling"].includes(result.status)) timer = setTimeout(load, 1200);
    } catch {
      if (!scope.signal.aborted) {
        unavailable = true;
        timer = setTimeout(load, 2500);
      }
    }
  }

  onMount(() => {
    void load();
    const clock = setInterval(() => {
      now = Date.now();
    }, 1000);
    return () => {
      scope.abort();
      clearTimeout(timer);
      clearInterval(clock);
    };
  });

  async function stop() {
    confirm.close();
    if (!active || stopping || unavailable) return;
    stopping = true;
    stopError = "";
    try {
      await api.cancel(id);
      await load();
    } catch {
      stopping = false;
      stopError = "Could not stop the job. Check its status and try again.";
    }
  }
</script>

<div class="summary">
  <div class="state" role="status" aria-atomic="true">
    {#if unavailable}
      <strong>Could not refresh job status</strong>
      <span>Open Jobs to check the latest state.</span>
    {:else if !current}
      <strong>Reading job status…</strong>
      <span>{output}</span>
    {:else if active}
      <strong>
        {stopping || current.cancel_requested || current.status === "cancelling"
          ? "Stopping…"
          : running
            ? "Running"
            : "Queued"}
      </strong>
      <span>{output}</span>
    {:else if current.status === "succeeded"}
      <strong><Status tone="ready">Done</Status></strong>
      {#if historic}<span>{historic}</span>
      {:else if typeof yCall === "string"}<YHaplogroup
          value={yCall}
          note={forceNote}
          metrics={current.result?.metrics}
        />
      {:else}<span>{summaryOutput}</span>{#if forceNote}<small>{forceNote}</small>{/if}{/if}
    {:else}
      <strong>
        <Status tone={stopped ? "neutral" : "failed"}>
          {stopped ? "Stopped" : interrupted ? "Interrupted" : "Failed"}
        </Status>
      </strong>
      <span>{shortReason || (stopped ? "The job was stopped." : "Open the log for details.")}</span>
    {/if}
  </div>
  {#if !unavailable && active}
    {#if timeRunning}<span>{` · ${timeRunning} elapsed`}</span>{/if}
    {#if running}
      <progress
        aria-label={current?.progress?.fraction_scope === "step" ? "Current step progress" : "Job progress"}
        max="1"
        value={measured}
      ></progress>
      {#if measured !== undefined}<span>
          {percent(measured)}{current?.progress?.fraction_scope === "step" ? " of current step" : ""}
        </span>{/if}
    {/if}
  {:else if !unavailable && current?.status === "succeeded" && finishedTime}
    <span>{` · ${finishedTime}`}</span>
  {/if}
  {#if stopError}<span class="stop-error" role="alert">{stopError}</span>{/if}
</div>
<div class="actions">
  {#if unavailable || !current || active}
    {#if active}<button
        class="ui-button"
        type="button"
        disabled={unavailable || stopping || !!current?.cancel_requested}
        onclick={() => confirm.showModal()}
      >
        Stop…
      </button>{/if}
    <a class="ui-button" href={jobHref(id)}>View job</a>
  {:else if current.status === "succeeded"}
    <button class="ui-button" type="button" onclick={edit}>Edit inputs</button>
    <button class="ui-button" type="button" onclick={again}>Run again</button>
    <a class="ui-button" data-kind="primary" href={readerHref(op, id) ?? jobHref(id)}>
      {historic ? "View anyway" : "View result"}
    </a>
  {:else}
    <button class="ui-button" type="button" onclick={edit}>Edit inputs</button>
    <button
      class="ui-button"
      type="button"
      onclick={() => {
        showLog = !showLog;
      }}
      aria-expanded={showLog}
    >
      {showLog ? "Hide log" : "View log"}
    </button>
  {/if}
</div>
{#if showLog}<div class="log"><JobLog {id} {api} initiallyOpen /></div>{/if}
<dialog class="job-dialog" aria-label="Stop this job?" bind:this={confirm}>
  <h3>Stop this job?</h3>
  <p>Stopping may leave partial output. This does not remove your input files.</p>
  <div class="actions">
    <button class="ui-button" type="button" onclick={() => confirm.close()}>Keep running</button>
    <button class="ui-button" type="button" data-kind="primary" onclick={stop}>Stop job</button>
  </div>
</dialog>

<style>
  .summary {
    flex: 1 1 210px;
    overflow-wrap: anywhere;
    min-width: 0;
  }
  .state {
    display: inline;
  }
  .state strong,
  .stop-error {
    display: block;
  }
  .summary span {
    color: var(--c-text-3);
    font-size: 13px;
  }
  .summary progress {
    display: block;
    width: min(230px, 100%);
    margin: 4px 0;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .log {
    flex-basis: 100%;
    min-width: 0;
  }
  dialog h3 {
    margin: 0;
  }
</style>
