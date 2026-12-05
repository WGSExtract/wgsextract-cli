<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import type { JobsApi } from "./api.ts";
  import { jobsText as text } from "./text.ts";

  let { id, api, initiallyOpen = false }: { id: string; api: JobsApi; initiallyOpen?: boolean } = $props();
  let log = $state("");
  let logState = $state<"idle" | "loading" | "error" | "ready">("idle");
  let disclosure: HTMLDetailsElement;
  let request: AbortController | undefined;

  async function load() {
    request?.abort();
    const active = (request = new AbortController());
    logState = "loading";
    try {
      const value = await api.log(id, active.signal);
      if (!active.signal.aborted) {
        log = value;
        logState = "ready";
      }
    } catch {
      if (!active.signal.aborted) logState = "error";
    }
  }
  onMount(() => {
    if (initiallyOpen) disclosure.open = true;
  });
  onDestroy(() => request?.abort());
</script>

<details
  class="job-log"
  bind:this={disclosure}
  ontoggle={(event) => {
    if (event.currentTarget.open) {
      if (logState !== "loading" && (!initiallyOpen || logState === "idle")) void load();
    } else {
      request?.abort();
      if (logState === "loading") logState = "idle";
    }
  }}
>
  <summary>{text.log}</summary>
  {#if logState === "loading"}<p role="status">{text.loadLog}</p>
  {:else if logState === "error"}<p role="alert">{text.logFailed}</p>
  {:else if logState === "ready" && !log}<p>{text.noLog}</p>{/if}
  {#if log}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Scrollable logs need keyboard focus.) -->
    <pre role="region" aria-label={text.log} tabindex="0">{log}</pre>
  {/if}
  <button type="button" class="job-button" disabled={logState === "loading"} onclick={load}>{text.refreshLog}</button>
</details>
