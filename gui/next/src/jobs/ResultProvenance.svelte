<script lang="ts">
  import { onDestroy } from "svelte";
  import type { JobProvenance, JobsApi } from "./api.ts";
  import { numberReported } from "./details.ts";
  import { duration } from "./format.ts";
  import { fileName } from "./result-details.ts";

  let { id, api }: { id: string; api: JobsApi } = $props();
  const controller = new AbortController();
  let provenance = $state<JobProvenance | null>();
  let status = $state<"idle" | "loading" | "loaded" | "error">("idle");
  onDestroy(() => controller.abort());

  async function load() {
    status = "loading";
    try {
      provenance = await api.provenance(id, controller.signal);
      status = "loaded";
    } catch {
      if (!controller.signal.aborted) status = "error";
    }
  }
</script>

<details
  class="job-log"
  ontoggle={(event) => {
    if (event.currentTarget.open && status === "idle") void load();
  }}
>
  <summary>Run details and provenance</summary>
  {#if status === "loading"}
    <p role="status">Loading run details…</p>
  {:else if status === "error"}
    <p role="alert">Couldn’t load the saved provenance.</p>
    <button class="job-button" type="button" onclick={load}>Try again</button>
  {:else if provenance}
    <dl>
      {#if provenance.version}<dt>WGS Extract</dt>
        <dd>{provenance.version}</dd>{/if}
      {#if numberReported(provenance.elapsed_s)}<dt>Run time</dt>
        <dd>{duration(provenance.elapsed_s)}</dd>{/if}
      {#if provenance.reference?.path || provenance.reference?.build}
        <dt>Reference</dt>
        <dd>{[provenance.reference.build, fileName(provenance.reference.path ?? "")].filter(Boolean).join(" · ")}</dd>
      {/if}
      {#each Object.entries(provenance.tools ?? {}) as [tool, version] (tool)}
        <dt>{tool}</dt>
        <dd>{version}</dd>
      {/each}
    </dl>
    {#if Object.keys(provenance.params ?? {}).length}
      <details>
        <summary>Recorded options</summary>
        <pre>{JSON.stringify(provenance.params, null, 2)}</pre>
      </details>
    {/if}
  {:else if status === "loaded"}
    <p>No provenance was saved for this job.</p>
  {/if}
</details>

<style>
  dl {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    gap: 3px 14px;
  }
  dd {
    margin: 0;
  }
  dt {
    font-weight: 600;
  }
</style>
