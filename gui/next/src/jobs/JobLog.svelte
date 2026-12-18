<script lang="ts">
  import { tick, untrack } from "svelte";
  import ArtifactActions from "../components/ArtifactActions.svelte";
  import { desktopLocation, desktopWebview } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { describeLogLoadError, type LogLoadErrorInfo } from "./action-errors.ts";
  import type { JobInvocation, JobsApi } from "./api.ts";
  import JobCommand from "./JobCommand.svelte";
  import { LOG_POLL_BASE_MS, nextLogPollDelayMs } from "./log.ts";
  import { jobsText as text } from "./text.ts";
  import { pollWhileVisible } from "../poll-visible.ts";
  const { installed, remote } = desktopLocation();

  let {
    id,
    api,
    running = false,
    showCommand = false,
    defaultOpen = false,
    command,
    errorSummary,
    open = $bindable(false),
  }: {
    id: string;
    api: JobsApi;
    running?: boolean;
    showCommand?: boolean;
    defaultOpen?: boolean;
    command?: string;
    errorSummary?: string;
    open?: boolean;
  } = $props();
  let initializedDefault = false;
  let latestJobId: string | undefined;
  let lastRefresh = 0;
  let latest = $state.raw<Awaited<ReturnType<JobsApi["log"]>>>();
  let shown = $state.raw<typeof latest>();
  let logState = $state<"loading" | "error" | "ready">("loading");
  let logError = $state<LogLoadErrorInfo>();
  let paused = $state(false);
  let notice = $state("");
  let refresh = $state(0);
  let viewport = $state<HTMLPreElement>();
  let invocation = $state<JobInvocation>();

  $effect(() => {
    if (defaultOpen && !initializedDefault) {
      initializedDefault = true;
      open = true;
    }
  });

  function follow() {
    paused = false;
    shown = latest;
    void tick().then(() => {
      if (viewport && !paused) viewport.scrollTop = viewport.scrollHeight;
    });
  }

  $effect(() => {
    if (!open || remote()) return;
    const jobId = id;
    const live = running;
    const jobApi = api;
    const revision = refresh;
    const forcedRefresh = revision !== lastRefresh;
    lastRefresh = revision;
    const request = new AbortController();
    if (showCommand) {
      void jobApi
        .get(jobId, request.signal)
        .then((job) => {
          if (!request.signal.aborted) invocation = job.invocation;
        })
        .catch(() => undefined);
    }
    const previousForJob = untrack(() => (latestJobId === jobId ? latest : undefined));
    let currentSnapshot = forcedRefresh ? undefined : previousForJob;
    let unchangedPolls = 0;
    if (forcedRefresh || latestJobId !== jobId) {
      latestJobId = jobId;
      latest = undefined;
      shown = undefined;
      logState = "loading";
    }
    void tick().then(() => {
      if (viewport && !paused) viewport.scrollTop = viewport.scrollHeight;
    });

    const stopPolling = pollWhileVisible(
      async (pollSignal) => {
        try {
          const value = await jobApi.log(jobId, pollSignal, currentSnapshot);
          if (pollSignal.aborted) return null;
          const contentChanged =
            currentSnapshot === undefined ||
            value.unchanged === false ||
            (value.unchanged === undefined &&
              (currentSnapshot.text !== value.text ||
                currentSnapshot.truncated !== value.truncated ||
                currentSnapshot.generation !== value.generation));
          const fullUrlChanged = currentSnapshot?.fullUrl !== value.fullUrl;
          currentSnapshot = value;
          logError = undefined;
          logState = "ready";
          if (contentChanged || fullUrlChanged) {
            latestJobId = jobId;
            latest = value;
          }
          if (contentChanged) {
            unchangedPolls = 0;
            if (!paused) follow();
          } else {
            unchangedPolls += 1;
          }
        } catch (failure) {
          if (!pollSignal.aborted) {
            logError = describeLogLoadError(failure);
            logState = "error";
            unchangedPolls += 1;
          }
        }
        return live ? nextLogPollDelayMs(unchangedPolls) : null;
      },
      LOG_POLL_BASE_MS,
      { signal: request.signal }
    );
    return () => {
      stopPolling();
      request.abort();
    };
  });

  async function copy() {
    if (!shown?.text) return;
    try {
      await navigator.clipboard.writeText(shown.text);
      notice = text.logCopied;
    } catch {
      notice = text.logCopyFailed;
    }
  }

  async function copyErrorAndLog() {
    const sections: string[] = [];
    const summary = errorSummary?.trim();
    if (summary) sections.push(`${text.copySectionError}: ${summary}`);
    const recordedCommand = (command ?? invocation?.command)?.trim();
    if (recordedCommand) sections.push(`${text.copySectionCommand}: ${recordedCommand}`);
    const visibleLog = shown?.text.trimEnd();
    if (visibleLog?.trim()) sections.push(`${text.copySectionLog}:\n${visibleLog}`);
    if (!sections.length) return;
    try {
      await navigator.clipboard.writeText(sections.join("\n\n"));
      notice = text.errorAndLogCopied;
    } catch {
      notice = text.logCopyFailed;
    }
  }
</script>

<details class="job-log" bind:open>
  <summary>{text.log}</summary>
  {#if open && remote()}
    <p>{message("next.jobs.logOnDesktop")}</p>
  {:else if open}
    {#if invocation}<JobCommand {invocation} />{/if}
    {#if logState === "loading" && !shown}<p role="status">{text.loadLog}</p>
    {:else if logState === "error"}<p role="alert">{logError?.message ?? text.logFailed}</p>
    {:else if logState === "ready" && !shown?.text.trim()}<p>{running ? text.waitForLog : text.noLog}</p>{/if}
    {#if shown?.text.trim()}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard scrolling needs a focus target.) -->
      <pre
        role="region"
        aria-label={text.jobOutput}
        tabindex="0"
        bind:this={viewport}
        onscroll={(event) => {
          const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
          if (scrollHeight - scrollTop - clientHeight > 4) paused = true;
          else if (paused) follow();
        }}>{shown.text}</pre>
    {/if}
    {#if shown?.truncated}<p>{text.logTruncated}</p>{/if}
    <div class="job-row">
      {#if paused}<button type="button" class="job-button" onclick={follow}>{text.followLog}</button>{/if}
      {#if shown?.text.trim()}
        <button type="button" class="job-button" onclick={copy}>{text.copyLog}</button>
      {/if}
      {#if errorSummary?.trim()}
        <button type="button" class="job-button" onclick={copyErrorAndLog}>{text.copyErrorAndLog}</button>
      {/if}
      {#if logState === "error" && logError?.recoverable === "reload"}
        <button type="button" class="job-button" onclick={() => window.location.reload()}>{text.actionReload}</button>
      {/if}
      {#if (installed || desktopWebview()) && latest?.fullUrl && (shown?.truncated || shown?.text.trim())}
        <ArtifactActions
          name={`${id}.log`}
          target={`logs/${id}`}
          viewable={false}
          nativeOpen={false}
          reveal={false}
          downloadLabel={text.fullLog}
        />
      {:else if latest?.fullUrl && (shown?.truncated || shown?.text.trim())}
        <a class="job-button" href={latest.fullUrl} download={`${id}.log`}>{text.fullLog}</a>
      {/if}
      {#if !running || logState === "error"}
        <button
          type="button"
          class="job-button"
          onclick={() => {
            refresh += 1;
          }}
        >
          {text.refreshLog}
        </button>
      {/if}
      {#if notice}<span role="status">{notice}</span>{/if}
    </div>
  {/if}
</details>
