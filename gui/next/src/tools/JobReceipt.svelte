<script lang="ts">
  import { onMount } from "svelte";
  import { lookupJob } from "./api.ts";

  let { id }: { id: string } = $props();
  let job = $state<Awaited<ReturnType<typeof lookupJob>>>();
  let loadState = $state<"loading" | "failure" | "ready">("loading");
  const scope = new AbortController();

  async function load() {
    loadState = "loading";
    try {
      job = await lookupJob(id, scope.signal);
      loadState = "ready";
    } catch {
      if (!scope.signal.aborted) loadState = "failure";
    }
  }

  onMount(() => {
    void load();
    return () => scope.abort();
  });
</script>

<a href="#tools">All tools</a>
<h1>Job status</h1>
<p>Job ID: <code>{id}</code></p>
{#if loadState === "loading"}
  <p role="status">Reading job status…</p>
{:else if loadState === "failure"}
  <p role="alert">Could not read this job from the server.</p>
{:else if job}
  <p role="status"><strong>{job.op}</strong> · {job.status}</p>
{/if}
<button type="button" disabled={loadState === "loading"} onclick={load}>Refresh status</button>
