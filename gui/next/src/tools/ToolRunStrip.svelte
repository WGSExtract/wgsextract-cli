<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount } from "svelte";
  import { fraction, type Job, type JobsApi } from "../jobs/api.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
  import { sharedJobsStore } from "../jobs/store.svelte.ts";
  import { duration, elapsed, jobHref, percent } from "../jobs/format.ts";
  import { pollWhileVisible, tickWhileVisible } from "../poll-visible.ts";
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
  const jobsStore = sharedJobsStore();
  let current = $state<Job & { result?: ToolJob["result"] }>();
  let now = $state(Date.now());
  let unavailable = $state(false);
  let stopping = $state(false);
  let stopError = $state("");
  let confirm: HTMLDialogElement;
  const liveJob = $derived(jobsStore?.jobs.get(id));
  const merged = $derived.by(() => {
    if (!current) return liveJob && liveJob.op === op ? liveJob : undefined;
    if (!liveJob || liveJob.op !== op) return current;
    const progress = jobsStore?.progress(liveJob) ?? liveJob.progress ?? current.progress;
    return { ...current, ...liveJob, progress, result: current.result ?? liveJob.result };
  });
  const running = $derived(merged?.status === "running");
  const progressClaims = getProgressClaims();
  const active = $derived(merged?.status === "queued" || running);
  // The strip has no polling of its own: a failed shared jobs refresh leaves an unfinished job's status unknown.
  const refreshFailed = $derived(unavailable || (jobsStore?.disconnected === true && (!current || active)));
  $effect(() => (!refreshFailed && running ? progressClaims.claim(id) : undefined));
  const timeRunning = $derived(merged && elapsed(merged.started, merged.finished ?? now));
  const measured = $derived(fraction(merged?.progress));
  const summaryOutput = $derived(resultHeadline(merged) ?? output);
  const yCall = $derived(op === "lineage/y" ? merged?.result?.metrics?.haplogroup : undefined);
  const historic = $derived(merged && historicYResultNotice(merged, person, file));
  const forceNote = $derived(yResultForceNote(merged));
  const stopped = $derived(merged?.status === "cancelled");
  const interrupted = $derived(merged?.status === "interrupted");
  const receiptSlug = $derived((merged && savedRecipeSlug(merged)) ?? slug);
  const receiptSelector = $derived(merged && savedRecipeSelector(merged));
  const savedSeconds = $derived(merged?.result?.provenance?.elapsed_s);
  const finishedTime = $derived(
    merged?.finished && timeRunning
      ? timeRunning
      : typeof savedSeconds === "number" && Number.isFinite(savedSeconds) && savedSeconds >= 0
        ? duration(savedSeconds)
        : undefined
  );
  async function load(signal: AbortSignal = scope.signal): Promise<boolean> {
    try {
      const result = await api.get(id, signal);
      if (signal.aborted) return false;
      if (result.id !== id || result.op !== op) {
        unavailable = true;
        return false;
      }
      current = result;
      unavailable = false;
      return ["queued", "running", "cancelling"].includes(result.status);
    } catch {
      if (!signal.aborted) unavailable = true;
      return true;
    }
  }

  onMount(() => {
    const stopClock = tickWhileVisible(() => {
      now = Date.now();
    }, 1000);
    let stopPoll: (() => void) | undefined;
    let unsubStore: (() => void) | undefined;
    if (jobsStore) {
      void load();
      unsubStore = jobsStore.subscribeJob(id, {
        onProgress(progress) {
          if (current) current = { ...current, progress };
        },
        onStatus(status) {
          if (status !== "queued" && status !== "running" && status !== "cancelling") {
            void load();
          }
        },
        onSnapshot(job) {
          if (job && job.op === op && !["queued", "running"].includes(job.status) && !current?.result) {
            void load();
          }
        },
      });
    } else {
      stopPoll = pollWhileVisible(
        async (signal) => {
          const keepGoing = await load(signal);
          if (!keepGoing) return null;
          return unavailable ? 2500 : 1200;
        },
        1200,
        { signal: scope.signal }
      );
    }
    return () => {
      scope.abort();
      unsubStore?.();
      stopPoll?.();
      stopClock();
    };
  });

  async function stop() {
    confirm.close();
    if (!active || stopping || refreshFailed) return;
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
    {#if refreshFailed}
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
      {#if typeof yCall === "string"}<YHaplogroup value={yCall} note={forceNote} metrics={current.result?.metrics} />
      {:else}<span>{summaryOutput}</span>{#if forceNote}<small>{forceNote}</small>{/if}{/if}
      {#if historic}<span>{historic}</span>{/if}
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
  {#if !refreshFailed && active}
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
  {:else if !refreshFailed && current?.status === "succeeded" && finishedTime}
    <span>{` · ${finishedTime}`}</span>
  {/if}
  {#if stopError}<span class="stop-error" role="alert">{stopError}</span>{/if}
</div>
<div class="actions">
  {#if refreshFailed || !current || active}
    {#if active}<button
        class="ui-button"
        type="button"
        disabled={refreshFailed || stopping || !!current?.cancel_requested}
        onclick={() => confirm.showModal()}
      >
        {message("next.ui.tools.toolRunStrip.stop")}
      </button>{/if}
    <a class="ui-button" href={jobHref(id)}>{message("next.ui.tools.toolRunStrip.view-job")}</a>
  {:else if current.status === "succeeded"}
    <button class="ui-button" type="button" onclick={edit}>{message("next.ui.tools.toolRunStrip.edit-inputs")}</button>
    <button class="ui-button" type="button" onclick={again}>{message("next.ui.tools.toolRunStrip.run-again")}</button>
    <a class="ui-button" data-kind="primary" href={readerHref(op, id, receiptSlug, receiptSelector) ?? jobHref(id)}>
      {message("next.ui.tools.toolRunStrip.view-result")}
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
