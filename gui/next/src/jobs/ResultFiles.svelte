<script lang="ts">
  import { FolderOpen } from "@lucide/svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import { exportDestination } from "../guided/export-destinations.ts";
  import ViewerButton from "../routes/access/ViewerButton.svelte";
  import { viewerFormat, type OpenViewer } from "../routes/access/viewer.ts";
  import { JobRequestError, type Job, type JobsApi, type SavedOutput, type SavedSource } from "./api.ts";
  import { bytes } from "./format.ts";
  import { listedFile, resultError } from "./result-details.ts";
  import { jobsText as text } from "./text.ts";

  let {
    job,
    api,
    demo,
    openViewer,
    source = $bindable(),
  }: {
    job: Job;
    api: JobsApi;
    demo: boolean;
    openViewer?: OpenViewer;
    source?: SavedSource;
  } = $props();
  const recorded = $derived((job.result?.outputs ?? []).map(listedFile));
  let checked = $state<SavedOutput[]>();
  let folderReceipt = $state<string>();
  const files = $derived(checked ?? recorded);
  const guides = $derived(
    job.op === "microarray" && job.status === "succeeded"
      ? files.flatMap((file) => {
          const guide = exportDestination(file);
          return guide && (!file.state || file.state === "available") ? [{ file, guide }] : [];
        })
      : []
  );
  let revision = $state(0);
  let scope: AbortController;
  let problem = $state("");
  let actionError = $state("");
  let revealing = $state<string>();
  const unavailable = {
    missing: "Moved or deleted",
    denied: "Not available to reveal",
    changed: "Changed since this run",
    not_saved: "Not saved by this run",
  };

  $effect(() => {
    const target = job.id;
    if (revision < 0 || demo || (recorded.length === 0 && job.op !== "microarray")) return;
    const controller = (scope = new AbortController());
    checked = undefined;
    folderReceipt = undefined;
    source = undefined;
    problem = "";
    void api
      .outputs(target, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          checked = value.files;
          folderReceipt = value.folderReceipt;
          source = value.source;
        }
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted)
          problem = resultError(failure instanceof JobRequestError ? failure.status : undefined);
      });
    return () => controller.abort();
  });

  async function reveal(receipt?: string) {
    if (!receipt || revealing) return;
    const active = scope;
    revealing = receipt;
    actionError = "";
    try {
      await api.reveal(job.id, receipt, active.signal);
    } catch (failure) {
      if (!active.signal.aborted)
        actionError = resultError(failure instanceof JobRequestError ? failure.status : undefined);
    } finally {
      revealing = undefined;
    }
  }
</script>

<section class="job-section" aria-labelledby="result-files-heading">
  <div class="section-head">
    <h2 id="result-files-heading">{text.files}</h2>
    {#if folderReceipt}
      <button
        type="button"
        class="ui-button"
        data-size="small"
        data-kind="primary"
        disabled={revealing !== undefined}
        onclick={() => reveal(folderReceipt)}
      >
        <FolderOpen size={15} aria-hidden="true" /> Show in folder
      </button>
    {/if}
  </div>
  {#if files.length}
    <ul class="sheet sheet-rows job-list">
      {#each files as file (file)}
        {@const guide = job.op === "microarray" && exportDestination(file)}
        <li class="sheet-row result-file">
          <samp class="sheet-row-main">{file.name}</samp>
          <span class="job-muted">
            {#if guide || file.label || file.kind}<strong>
                {guide ? guide.format : (file.label ?? file.kind)}
              </strong>{/if}
            {#if typeof file.size_bytes === "number"}{guide || file.label || file.kind ? " · " : ""}{bytes(
                file.size_bytes
              )}{/if}
          </span>
          {#if openViewer && file.outputIndex !== undefined && file.state !== "not_saved" && viewerFormat(file.name)}
            <ViewerButton
              entry={{ source: "result", jobId: job.id, outputIndex: file.outputIndex, name: file.name }}
              open={openViewer}
            />
          {/if}
          {#if !folderReceipt && file.state === "available" && file.receipt}
            <button
              type="button"
              class="job-button"
              disabled={revealing !== undefined}
              onclick={() => reveal(file.receipt)}
              aria-label={`Show ${file.name} in folder`}
            >
              <FolderOpen size={15} aria-hidden="true" /> Show in folder
            </button>
          {:else if file.state && file.state !== "available"}
            <span class="job-muted">{unavailable[file.state]}</span>
          {/if}
        </li>
      {/each}
    </ul>
    {#if !demo && !checked && !problem}<p class="job-muted" role="status">Checking saved files…</p>{/if}
  {:else}
    <p class="job-muted">{text.noFiles}</p>
  {/if}
  {#if problem || actionError}
    <StateNotice kind="failed" title={actionError || problem} announce={actionError ? "alert" : "status"}>
      {#snippet actions()}
        <button
          type="button"
          class="job-button"
          onclick={() => {
            actionError = "";
            revision++;
          }}
        >
          Refresh files
        </button>
      {/snippet}
    </StateNotice>
  {/if}
  {#if guides.length}
    <details class="file-explainer job-log">
      <summary>What are these files?</summary>
      <p>
        These are tables of genetic markers, not copies of a whole genome. The CombinedKit brings different chip marker
        lists together. Sites decide which layouts they accept, and uncalled markers or limited overlap can affect
        matches.
      </p>
      <p><a href="#learn/files">DNA-test exports and their limits</a></p>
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
          {#if guide.steps}
            <p>File: <samp>{file.name}</samp></p>
            <ol>
              {#each guide.steps as step (step)}<li>{step}</li>{/each}
            </ol>
          {:else}
            <ol>
              <li>Sign in at gedmatch.com and review the privacy terms and kit visibility choices.</li>
              <li>In the DNA upload area, choose the <strong>generic upload</strong> option.</li>
              <li>
                If GEDmatch accepts this format, select {file.name.toLowerCase().endsWith(".txt")
                  ? "the plain-text file "
                  : ""}<samp>{file.name}</samp> as saved.
              </li>
            </ol>
          {/if}
        </li>
      {/each}
    </ul>
    <p class="job-muted privacy">
      Uploading shares genotypes with that site. Read its privacy terms first. WGS Extract doesn’t upload these files.
    </p>
  </section>
{/if}

<style>
  .section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
  }
  .section-head h2 {
    margin: 0;
  }
  .result-file {
    flex-wrap: wrap;
    padding: 14px 16px;
  }
  .result-file samp,
  .guides samp {
    font-size: 0.92em;
  }
  .result-file strong {
    color: var(--c-text);
  }
  .file-explainer {
    margin-top: 10px;
  }
  p,
  .guides ol {
    margin: 6px 0 0;
  }
  .guides h3 {
    margin: 0;
    font-size: inherit;
  }
  .guides > li {
    padding: 16px;
  }
  .guides ol {
    padding-inline-start: 1.4em;
  }
  .guides ol li {
    padding: 0;
    margin-top: 7px;
  }
  .job-section .privacy {
    margin-top: 8px;
    max-width: none;
  }
</style>
