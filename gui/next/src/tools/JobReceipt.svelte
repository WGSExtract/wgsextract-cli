<script lang="ts">
  import { onMount } from "svelte";
  import { ArrowRight } from "@lucide/svelte";
  import { lookupJob } from "./api.ts";
  import { readerKind } from "./catalog.ts";
  import ArtifactReader from "./ArtifactReader.svelte";
  import Status from "../components/Status.svelte";
  import { formatValue, humanKey } from "./result-values.ts";

  let {
    id,
    op,
    reader = false,
    dryRun = false,
  }: { id: string; op: string; reader?: boolean; dryRun?: boolean } = $props();
  let job = $state<Awaited<ReturnType<typeof lookupJob>>>();
  let loadState = $state<"loading" | "failure" | "ready">("loading");
  const scope = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  const resultKind = $derived(readerKind(op));
  const facts = $derived(
    Object.entries({ ...job?.result?.metrics, ...job?.result?.details }).filter(
      ([, value]) => value == null || ["string", "number", "boolean"].includes(typeof value)
    )
  );

  async function load() {
    try {
      job = await lookupJob(id, scope.signal);
      if (job.op !== op) {
        job = undefined;
        loadState = "failure";
        return;
      }
      loadState = "ready";
      if (!scope.signal.aborted && ["queued", "running", "cancelling"].includes(job.status))
        timer = setTimeout(load, 1500);
    } catch {
      if (!scope.signal.aborted) loadState = "failure";
    }
  }

  onMount(() => {
    void load();
    return () => {
      scope.abort();
      clearTimeout(timer);
    };
  });
</script>

<section class="sheet sheet-pad tool-receipt" aria-label={dryRun ? "Dry-run receipt" : "Job receipt"}>
  <h3>{dryRun ? "Dry run" : job?.status === "succeeded" ? "Result saved" : "Job receipt"}</h3>
  {#if loadState === "loading"}
    <p role="status">Reading job status…</p>
  {:else if loadState === "failure"}
    <p role="alert">This job receipt is unavailable or belongs to another operation.</p>
    <button class="ui-button" type="button" onclick={load}>Refresh status</button>
  {:else if job}
    <p role="status">
      <Status
        tone={job.status === "succeeded"
          ? "ready"
          : job.status === "failed"
            ? "failed"
            : job.status === "running"
              ? "being_made"
              : "neutral"}
      >
        {humanKey(job.status)}{job.error?.message ? ` · ${job.error.message}` : ""}
      </Status>
    </p>
  {/if}
  <a class="ui-button" data-kind="primary" href={`#jobs/${encodeURIComponent(id)}`}>
    {dryRun ? "View dry run" : "View job"}
    <ArrowRight size={16} aria-hidden="true" />
  </a>
  {#if reader && job?.status === "succeeded"}
    {#if resultKind === "variants" || resultKind === "report"}
      <ArtifactReader {id} kind={resultKind} />
    {:else if resultKind === "inspection"}
      <h4>File facts</h4>
      {#if facts.length}
        <dl>
          {#each facts as [key, value] (key)}<div>
              <dt>{humanKey(key)}</dt>
              <dd>{formatValue(value)}</dd>
            </div>{/each}
        </dl>
      {:else}<p>No summary facts reported.</p>{/if}
      {#if job.result?.details}
        <details class="tool-disclosure">
          <summary>All reported details</summary>
          <pre>{JSON.stringify(job.result.details, null, 2)}</pre>
        </details>
      {/if}
    {/if}
  {/if}
</section>

<style>
  .tool-receipt {
    margin-block: var(--sp-3);
  }
  h3,
  h4 {
    margin: 0;
  }
  h4 {
    margin-top: 14px;
  }
  dl {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(128px, 1fr));
    gap: 12px;
  }
  dt {
    color: var(--c-text-3);
    font-size: 12px;
  }
  dd {
    margin: 0;
    overflow-wrap: anywhere;
  }
  pre {
    font-size: 12px;
    overflow: auto;
  }
</style>
