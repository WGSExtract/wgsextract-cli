<script lang="ts">
  import { tick } from "svelte";
  import ArtifactActions from "../components/ArtifactActions.svelte";
  import { desktopLocation, desktopWebview } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import type { JobInvocation, JobsApi } from "./api.ts";
  import JobCommand from "./JobCommand.svelte";
  import { jobsText as text } from "./text.ts";
  const { installed, remote } = desktopLocation();

  let {
    id,
    api,
    running = false,
    showCommand = false,
  }: {
    id: string;
    api: JobsApi;
    running?: boolean;
    showCommand?: boolean;
  } = $props();
  let open = $state(false);
  let latest = $state.raw<Awaited<ReturnType<JobsApi["log"]>>>();
  let shown = $state.raw<typeof latest>();
  let logState = $state<"loading" | "error" | "ready">("loading");
  let paused = $state(false);
  let notice = $state("");
  let refresh = $state(0);
  let viewport = $state<HTMLPreElement>();
  let invocation = $state<JobInvocation>();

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
    const request = new AbortController();
    if (showCommand) {
      void jobApi
        .get(jobId, request.signal)
        .then((job) => {
          if (!request.signal.aborted) invocation = job.invocation;
        })
        .catch(() => undefined);
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    if (revision) logState = "loading";
    void tick().then(() => {
      if (viewport && !paused) viewport.scrollTop = viewport.scrollHeight;
    });

    async function read() {
      try {
        const value = await jobApi.log(jobId, request.signal);
        if (request.signal.aborted) return;
        const changed = latest?.text !== value.text || latest.truncated !== value.truncated;
        latest = value;
        logState = "ready";
        if (!paused && changed) follow();
      } catch {
        if (!request.signal.aborted) logState = "error";
      }
      if (live && !request.signal.aborted) timer = setTimeout(() => void read(), 1200);
    }
    void read();
    return () => {
      clearTimeout(timer);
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
</script>

<details class="job-log" bind:open>
  <summary>{text.log}</summary>
  {#if open && remote()}
    <p>{message("next.jobs.logOnDesktop")}</p>
  {:else if open}
    {#if invocation}<JobCommand {invocation} />{/if}
    {#if logState === "loading" && !shown}<p role="status">{text.loadLog}</p>
    {:else if logState === "error"}<p role="alert">{text.logFailed}</p>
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
