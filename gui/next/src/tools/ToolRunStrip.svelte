<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount } from "svelte";
  import { fraction, type Job, type JobsApi } from "../jobs/api.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
  import { duration, elapsed, jobHref, percent } from "../jobs/format.ts";
  import { savedRecipeSelector, savedRecipeSlug } from "../jobs/details.ts";
  import { resultHeadline } from "../jobs/result-headline.ts";
  import JobLog from "../jobs/JobLog.svelte";
  import JobCommand from "../jobs/JobCommand.svelte";
  import JobFailure from "../jobs/JobFailure.svelte";
  import Status from "../components/Status.svelte";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { historicYResultNotice, yResultForceNote } from "../sample-sex.ts";
  import type { ToolJob } from "./api.ts";
  import { readerHref } from "./result-readers.ts";

  let {
    id,
    op,
    slug,
    output,
    api,
    again,
    edit,
    person,
    file,
  }: {
    id: string;
    op: string;
    slug: string;
    output: string;
    api: JobsApi;
    again: () => void;
    edit: () => void;
    person?: Person;
    file?: GenomeFile;
  } = $props();
  const scope = new AbortController();
  let current = $state<Job & { result?: ToolJob["result"] }>();
  let now = $state(Date.now());
  let unavailable = $state(false);
  let stopping = $state(false);
  let stopError = $state("");
  let confirm: HTMLDialogElement;
  let timer: ReturnType<typeof setTimeout>;
  const running = $derived(current?.status === "running");
  const progressClaims = getProgressClaims();
  $effect(() => (!unavailable && running ? progressClaims.claim(id) : undefined));
  const active = $derived(current?.status === "queued" || running);
  const timeRunning = $derived(current && elapsed(current.started, current.finished ?? now));
  const measured = $derived(fraction(current?.progress));
  const summaryOutput = $derived(resultHeadline(current) ?? output);
  const yCall = $derived(op === "lineage/y" ? current?.result?.metrics?.haplogroup : undefined);
  const historic = $derived(current && historicYResultNotice(current, person, file));
  const forceNote = $derived(yResultForceNote(current));
  const stopped = $derived(current?.status === "cancelled");
  const interrupted = $derived(current?.status === "interrupted");
  const receiptSlug = $derived((current && savedRecipeSlug(current)) ?? slug);
  const receiptSelector = $derived(current && savedRecipeSelector(current));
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
      const result = await api.get(id, scope.signal);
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
      <strong>{message("next.ui.tools.toolRunStrip.could-not-refresh-job-status")}</strong>
      <span>{message("next.ui.tools.toolRunStrip.open-jobs-to-check-the-latest")}</span>
    {:else if !current}
      <strong>{message("next.ui.tools.toolRunStrip.reading-job-status")}</strong>
      <span>{output}</span>
    {:else if active}
      <strong>
        {stopping || current.cancel_requested
          ? message("next.ui.tools.toolRunStrip.stopping")
          : running
            ? message("next.ui.tools.toolRunStrip.running")
            : message("next.ui.tools.toolRunStrip.queued")}
      </strong>
      <span>{output}</span>
    {:else if current.status === "succeeded"}
      <strong><Status tone="ready">{message("next.ui.tools.toolRunStrip.done")}</Status></strong>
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
          {stopped
            ? message("next.ui.tools.toolRunStrip.stopped")
            : interrupted
              ? message("next.ui.tools.toolRunStrip.interrupted")
              : message("next.ui.tools.toolRunStrip.failed")}
        </Status>
      </strong>
      {#if stopped}<span>{message("next.ui.tools.toolRunStrip.the-job-was-stopped")}</span>
      {:else}<JobFailure job={current} inline />{/if}
    {/if}
  </div>
  {#if !unavailable && active}
    {#if timeRunning}<span>
        {message("next.ui.tools.toolRunStrip.timerunning-elapsed", { timeRunning: timeRunning })}
      </span>{/if}
    {#if running}
      <progress
        aria-label={current?.progress?.fraction_scope === "step"
          ? message("next.ui.tools.toolRunStrip.current-step-progress")
          : message("next.ui.tools.toolRunStrip.job-progress")}
        max="1"
        value={measured}
      ></progress>
      {#if measured !== undefined}<span>
          {percent(measured)}{current?.progress?.fraction_scope === "step"
            ? message("next.ui.tools.toolRunStrip.of-current-step")
            : ""}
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
        {message("next.ui.tools.toolRunStrip.stop")}
      </button>{/if}
    <a class="ui-button" href={jobHref(id)}>{message("next.ui.tools.toolRunStrip.view-job")}</a>
  {:else if current.status === "succeeded"}
    <button class="ui-button" type="button" onclick={edit}>{message("next.ui.tools.toolRunStrip.edit-inputs")}</button>
    <button class="ui-button" type="button" onclick={again}>{message("next.ui.tools.toolRunStrip.run-again")}</button>
    <a class="ui-button" data-kind="primary" href={readerHref(op, id, receiptSlug, receiptSelector) ?? jobHref(id)}>
      {historic ? message("next.ui.tools.toolRunStrip.view-anyway") : message("next.ui.tools.toolRunStrip.view-result")}
    </a>
  {:else}
    <button class="ui-button" type="button" onclick={edit}>{message("next.ui.tools.toolRunStrip.edit-inputs")}</button>
  {/if}
</div>
<div class="log">
  {#if current?.invocation}<JobCommand invocation={current.invocation} />{/if}
  <JobLog {id} {api} running={!current || active} />
</div>
<dialog class="job-dialog" aria-label={message("next.ui.tools.toolRunStrip.stop-this-job")} bind:this={confirm}>
  <h3>{message("next.ui.tools.toolRunStrip.stop-this-job")}</h3>
  <p>{message("next.ui.tools.toolRunStrip.stopping-may-leave-partial-output-this")}</p>
  <div class="actions">
    <button class="ui-button" type="button" onclick={() => confirm.close()}>
      {message("next.ui.tools.toolRunStrip.keep-running")}
    </button>
    <button class="ui-button" type="button" data-kind="primary" onclick={stop}>
      {message("next.ui.tools.toolRunStrip.stop-job")}
    </button>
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
