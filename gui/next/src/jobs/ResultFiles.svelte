<script lang="ts">
  import { message } from "../locale.ts";
  import { canNativeOpen } from "../components/artifact-actions.ts";
  import { FolderOpen } from "@lucide/svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import ArtifactActions from "../components/ArtifactActions.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { exportDestination } from "../guided/export-destinations.ts";
  import { viewerFormat, type OpenViewer } from "../routes/access/viewer.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import ArtifactReader from "../tools/ArtifactReader.svelte";
  import { describeJobActionError, formatTechnicalMeta, type JobActionErrorInfo } from "./action-errors.ts";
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
  const { remote, localDesktop } = desktopLocation();
  const outputs = $derived(job.result?.outputs ?? []);
  const recorded = $derived(outputs.map(listedFile));
  let checked = $state<SavedOutput[]>();
  let folderReceipt = $state<string>();
  const files = $derived(checked ?? recorded);
  const guides = $derived(
    job.op === "microarray/make" && job.status === "succeeded" && (demo || checked)
      ? files.flatMap((file) => {
          const guide = exportDestination(file);
          return guide && (!file.state || file.state === "available") ? [{ file, guide }] : [];
        })
      : []
  );
  let revision = $state(0);
  let scope: AbortController;
  let checking = $state(false);
  let problem = $state<JobActionErrorInfo>();
  let actionError = $state<JobActionErrorInfo>();
  const activeError = $derived(actionError ?? problem);
  let revealing = $state<string>();
  let reading = $state<{ receipt: string; kind: "report" | "variants" }>();
  let readerHeading = $state<HTMLElement>();
  const unavailable = $derived({
    missing: message("next.jobs.outputs.unavailable.missing"),
    denied: message("next.jobs.outputs.unavailable.denied"),
    changed: message("next.jobs.outputs.unavailable.changed"),
    not_saved: message("next.jobs.outputs.unavailable.notSaved"),
  });

  $effect(() => {
    const target = job.id;
    if (revision < 0 || demo || (recorded.length === 0 && job.op !== "microarray/make")) {
      checking = false;
      return;
    }
    const controller = (scope = new AbortController());
    checking = true;
    checked = undefined;
    folderReceipt = undefined;
    source = undefined;
    problem = undefined;
    void api
      .outputs(target, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          checking = false;
          checked = value.files;
          folderReceipt = value.folderReceipt;
          source = value.source;
        }
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) {
          checking = false;
          problem = describeJobActionError(failure, {
            fallback: resultError(failure instanceof JobRequestError ? failure.status : undefined),
            preferFallbackTitle: true,
          });
        }
      });
    return () => controller.abort();
  });

  async function reveal(receipt?: string) {
    if (!receipt || revealing) return;
    const active = scope;
    revealing = receipt;
    actionError = undefined;
    try {
      await api.reveal(job.id, receipt, active.signal);
    } catch (failure) {
      if (!active.signal.aborted) {
        actionError = describeJobActionError(failure, {
          fallback: resultError(failure instanceof JobRequestError ? failure.status : undefined),
          preferFallbackTitle: true,
        });
      }
    } finally {
      revealing = undefined;
    }
  }
</script>

<section class="job-section" aria-labelledby="result-files-heading">
  <div class="section-head">
    <h2 id="result-files-heading">{text.files}</h2>
    {#if folderReceipt && localDesktop()}
      <button
        type="button"
        class="ui-button"
        data-size="small"
        data-kind="primary"
        disabled={revealing !== undefined}
        onclick={() => reveal(folderReceipt)}
      >
        <FolderOpen size={16} aria-hidden="true" />
        {message("next.jobs.openOutputFolder")}
      </button>
    {/if}
  </div>
  {#if files.length}
    <ul class="sheet sheet-rows job-list">
      {#each files as file, index (file)}
        {@const guide = job.op === "microarray/make" && exportDestination(file)}
        {@const path = !remote() ? outputs[file.outputIndex ?? index]?.path : undefined}
        <li class="sheet-row result-file">
          <div class="sheet-row-main">
            <samp>{file.name}</samp>
            {#if path}<samp class="job-muted output-path">{path}</samp>{/if}
          </div>
          <span class="job-muted">
            {#if guide || file.label || file.kind}<strong>
                {guide ? guide.format : (file.label ?? file.kind)}
              </strong>{/if}
            {#if typeof file.size_bytes === "number"}{guide || file.label || file.kind ? " · " : ""}{bytes(
                file.size_bytes
              )}{/if}
          </span>
          {#if file.state === "available" && file.receipt}
            {@const receipt = file.receipt}
            {@const outputIndex = file.outputIndex}
            {@const reader =
              job.op === "report/make" && file.role === "report_json"
                ? "report"
                : job.op === "vcf/export" && file.role === "variant_table" && /\.tsv$/i.test(file.name)
                  ? "variants"
                  : undefined}
            <ArtifactActions
              name={file.name}
              target={`jobs/${job.id}/${receipt}`}
              viewable={file.viewable === true}
              nativeOpen={canNativeOpen(file.name)}
              openFirst={false}
              reveal={!folderReceipt}
              read={reader &&
                (() => {
                  reading = reading?.receipt === receipt ? undefined : { receipt, kind: reader };
                  if (reading) requestAnimationFrame(() => readerHeading?.focus());
                })}
              viewer={openViewer && outputIndex !== undefined && viewerFormat(file.name)
                ? (opener: HTMLButtonElement) =>
                    openViewer({ source: "result", jobId: job.id, outputIndex, name: file.name }, opener)
                : undefined}
            />
            {#if reading?.receipt === receipt}
              <div class="result-reader" tabindex="-1" bind:this={readerHeading}>
                <ArtifactReader id={job.id} kind={reading.kind} />
              </div>
            {/if}
          {:else if file.state && file.state !== "available"}
            <span class="job-muted">{unavailable[file.state]}</span>
          {/if}
        </li>
      {/each}
    </ul>
    {#if checking}<p class="job-muted" role="status">
        {message("next.ui.jobs.resultFiles.checking-saved-files")}
      </p>{/if}
  {:else}
    <p class="job-muted">{text.noFiles}</p>
  {/if}
  {#if activeError}
    {@const technical = formatTechnicalMeta(activeError)}
    <StateNotice
      kind="failed"
      title={activeError.title}
      announce={actionError ? "alert" : "status"}
      description={activeError.detail || technical ? fileErrorDetails : undefined}
    >
      {#snippet actions()}
        {#if activeError.recoverable === "reload"}
          <button type="button" class="job-button" onclick={() => window.location.reload()}>
            {text.actionReload}
          </button>
        {/if}
        <button
          type="button"
          class="job-button"
          onclick={() => {
            actionError = undefined;
            revision++;
          }}
        >
          {message("next.ui.jobs.resultFiles.refresh-files")}
        </button>
        <button
          type="button"
          class="job-button"
          onclick={() => {
            actionError = undefined;
            problem = undefined;
          }}
        >
          {text.actionDismiss}
        </button>
      {/snippet}
    </StateNotice>
  {/if}
  {#if guides.length}
    <div class="file-explainer job-muted">
      <p>{message("next.ui.jobs.resultFiles.these-are-tables-of-genetic-markers")}</p>
      <p>
        <TermLink mode="tooltip" term="kit" /><span class="term-sep" aria-hidden="true">·</span><a
          href="/next/learn/files/kits"
        >
          {message("next.ui.jobs.resultFiles.dna-test-exports-and-their-limits")}
        </a>
      </p>
    </div>
  {/if}
</section>

{#if guides.length}
  <section class="job-section" aria-labelledby="result-guide-heading">
    <h2 id="result-guide-heading">{message("next.ui.jobs.resultFiles.what-to-do-next")}</h2>
    <p class="job-muted privacy">
      {message("next.ui.jobs.resultFiles.uploading-shares-genotypes-with-that-site")}
    </p>
    <ul class="sheet sheet-rows job-list guides">
      {#each guides as { file, guide } (file)}
        <li>
          <h3>{guide.name}</h3>
          {#if guide.steps}
            <p>{message("next.ui.jobs.resultFiles.file")} <samp>{file.name}</samp></p>
            <ol>
              {#each guide.steps as step (step)}<li>{step}</li>{/each}
            </ol>
          {:else}
            <ol>
              <li>{message("next.ui.jobs.resultFiles.sign-in-at-gedmatch-com-and")}</li>
              <li>
                {message("next.ui.jobs.resultFiles.in-the-dna-upload-area-choose")}
                <strong>{message("next.ui.jobs.resultFiles.generic-upload")}</strong>
                {message("next.ui.jobs.resultFiles.option")}
              </li>
              <li>
                {message("next.ui.jobs.resultFiles.if-gedmatch-accepts-this-format-select")}
                {file.name.toLowerCase().endsWith(".txt") ? message("next.context.plainTextFile") : ""}<samp>
                  {file.name}
                </samp>
                {message("next.ui.jobs.resultFiles.as-saved")}
              </li>
            </ol>
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}

{#snippet fileErrorDetails()}
  {#if activeError}
    {#if activeError.detail}<p class="action-error-detail">{activeError.detail}</p>{/if}
    {@const technical = formatTechnicalMeta(activeError)}
    {#if technical}
      <details class="action-error-technical">
        <summary>{message("next.jobs.failure.technical")}</summary>
        <p><code>{technical}</code></p>
      </details>
    {/if}
  {/if}
{/snippet}

<style>
  .action-error-detail {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .action-error-technical {
    margin-top: 4px;
  }
  .action-error-technical summary {
    cursor: pointer;
    width: fit-content;
  }
  .action-error-technical p {
    margin: 4px 0 0;
  }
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
  .result-file .sheet-row-main {
    flex: 1 1 14rem;
  }
  .result-file samp,
  .guides samp {
    font-size: 0.92em;
  }
  .output-path {
    display: block;
    overflow-wrap: anywhere;
  }
  .result-file strong {
    color: var(--c-text);
  }
  .result-reader {
    flex-basis: 100%;
    min-width: 0;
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
