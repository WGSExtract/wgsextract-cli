<script lang="ts">
  import { FolderOpen } from "@lucide/svelte";
  import { exportDestination } from "../guided/export-destinations.ts";
  import ViewerButton from "../routes/access/ViewerButton.svelte";
  import { viewerFormat, type OpenViewer } from "../routes/access/viewer.ts";
  import { JobRequestError, type Job, type JobsApi, type SavedOutput } from "./api.ts";
  import { bytes } from "./format.ts";
  import { listedFile, resultError } from "./result-details.ts";
  import { jobsText as text } from "./text.ts";

  let { job, api, demo, openViewer, source = $bindable() }: {
    job: Job; api: JobsApi; demo: boolean; openViewer?: OpenViewer; source?: string;
  } = $props();
  const recorded = $derived((job.result?.outputs ?? []).map(listedFile));
  let checked = $state<SavedOutput[]>();
  const files = $derived(checked ?? recorded);
  const guides = $derived(job.op === "microarray" && job.status === "succeeded"
    ? files.flatMap((file) => {
      const guide = exportDestination(file);
      return guide && (!file.state || file.state === "available") ? [{ file, guide }] : [];
    }) : []);
  let revision = $state(0);
  let scope: AbortController;
  let problem = $state("");
  let actionError = $state("");
  let revealing = $state<string>();
  const unavailable = {
    missing: "Moved or deleted", denied: "Not available to reveal", changed: "Changed since this run", not_saved: "Not saved by this run",
  };

  $effect(() => {
    const target = job.id;
    if (revision < 0 || demo || (recorded.length === 0 && job.op !== "microarray")) return;
    const controller = scope = new AbortController();
    checked = undefined;
    source = undefined;
    problem = "";
    void api.outputs(target, controller.signal).then((value) => {
      if (!controller.signal.aborted) {
        checked = value.files;
        source = value.source;
      }
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) problem = resultError(failure instanceof JobRequestError ? failure.status : undefined);
    });
    return () => controller.abort();
  });

  async function reveal(file: SavedOutput) {
    if (!file.receipt || revealing) return;
    const active = scope;
    revealing = file.receipt;
    actionError = "";
    try {
      await api.reveal(job.id, file.receipt, active.signal);
    } catch (failure) {
      if (!active.signal.aborted) actionError = resultError(failure instanceof JobRequestError ? failure.status : undefined);
    } finally { revealing = undefined; }
  }
</script>

<section class="job-section" aria-labelledby="result-files-heading">
  <h2 id="result-files-heading">{text.files}</h2>
  {#if files.length}
    <ul class="sheet sheet-rows job-list">
      {#each files as file (file)}
        {@const guide = job.op === "microarray" && exportDestination(file)}
        <li class="sheet-row result-file">
          <div class="sheet-row-main">
            <samp>{file.name}</samp>
            {#if guide || file.label || file.kind}
              <div class="job-muted">{guide ? guide.format : file.label ?? file.kind}</div>
            {/if}
          </div>
          {#if typeof file.size_bytes === "number"}<span class="job-muted">{bytes(file.size_bytes)}</span>{/if}
          {#if openViewer && file.outputIndex !== undefined && file.state !== "not_saved" && viewerFormat(file.name)}
            <ViewerButton entry={{ source: "result", jobId: job.id, outputIndex: file.outputIndex, name: file.name }} open={openViewer} />
          {/if}
          {#if file.state === "available"}
            <button type="button" class="job-button" disabled={revealing !== undefined} onclick={() => reveal(file)}
              aria-label={`Show ${file.name} in folder`}><FolderOpen size={15} aria-hidden="true" /> Show in folder</button>
          {:else if file.state}
            <span class="job-muted">{unavailable[file.state]}</span>
          {/if}
        </li>
      {/each}
    </ul>
    {#if !demo && !checked && !problem}<p class="job-muted" role="status">Checking saved files…</p>{/if}
    {#if problem || actionError}
      <p role="alert">{problem || actionError}</p>
      <button type="button" class="job-button" onclick={() => { actionError = ""; revision++; }}>Refresh files</button>
    {/if}
  {:else}
    <p class="job-muted">{text.noFiles}</p>
  {/if}
  {#if guides.length}
    <details class="file-explainer job-log">
      <summary>What are these files?</summary>
      <p>The DNA-test exports are marker tables, not whole genomes. A matching layout does not guarantee a site accepts the file or can find matches.</p>
    </details>
  {/if}
</section>

{#if guides.length}
  <section class="job-section" aria-labelledby="result-guide-heading">
    <h2 id="result-guide-heading">What to do next</h2>
    <ul class="sheet sheet-rows job-list guides">
      {#each guides as { file, guide } (file)}
        <li>
          <h3>{guide.name}</h3>
          <p>File: <samp>{file.name}</samp></p>
          <ol>{#each guide.steps as step (step)}<li>{step}</li>{/each}</ol>
        </li>
      {/each}
    </ul>
    <p class="job-muted privacy">These are instructions only. Sharing a file with another service discloses genotypes to that service; read its privacy terms first.</p>
  </section>
{/if}

<style>
  .result-file { flex-wrap: wrap; }
  .job-button { gap: 5px; }
  .file-explainer { padding-top: 9px; margin-top: 10px; border-top: 1px solid var(--c-border); }
  p, .guides ol { margin: 6px 0 0; }
  .guides h3 { margin: 0; font-size: inherit; }
  .guides > li { padding: 12px 14px; }
  .guides ol { padding-inline-start: 1.4em; }
  .guides ol li { padding: 0; margin-top: 4px; }
  .job-section .privacy { margin-top: 8px; }
</style>
