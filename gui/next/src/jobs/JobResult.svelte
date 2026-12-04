<script lang="ts">
  import { JobRequestError, type Job, type JobsApi } from "./api.ts";
  import { bytes, jobHref, time } from "./format.ts";
  import JobLog from "./JobLog.svelte";
  import { jobsText as text, statusLabel } from "./text.ts";
  import ConvertJob from "../guided/ConvertJob.svelte";
  import { moveOp } from "../guided/verification.ts";
  import ViewerButton from "../routes/access/ViewerButton.svelte";
  import { viewerFormat, type OpenViewer } from "../routes/access/viewer.ts";

  let { id, api, onConversionChanged, openViewer }: {
    id: string; api: JobsApi; onConversionChanged: (id: string) => void; openViewer?: OpenViewer;
  } = $props();
  let job = $state<Job>();
  let error = $state<"missing" | "other">();
  let request: AbortController | undefined;
  const diagnostic = $derived(job?.result?.error ?? job?.error);

  function load(target: string) {
    request?.abort();
    const active = request = new AbortController();
    error = undefined;
    job = undefined;
    void api.get(target, active.signal).then((value) => {
      if (!active.signal.aborted) job = value;
    }).catch((failure: unknown) => {
      if (!active.signal.aborted) {
        error = failure instanceof JobRequestError && failure.status === 404 ? "missing" : "other";
      }
    });
  }

  $effect(() => {
    load(id);
    return () => request?.abort();
  });
</script>

{#if job?.op === moveOp}
  <ConvertJob {id} onSuccess={onConversionChanged} />
{:else}
<div class="jobs-page">
  <header class="heading">
    <div>
      <a class="back" href="#jobs">{text.back}</a>
      <h1>{job?.op ?? text.result}</h1>
      {#if job}<p>{statusLabel[job.status]}{job.finished ? ` · ${time(job.finished, true)}` : ""}</p>{/if}
    </div>
  </header>
  {#if error}
    <p role="alert">{error === "missing" ? text.resultMissing : text.resultError}</p>
    {#if error === "other"}<button type="button" class="job-button" onclick={() => load(id)}>{text.retry}</button>{/if}
  {:else if !job}
    <p role="status">{text.loading}</p>
  {:else}
    {#if job.result}
      <section class="job-section">
        <h2>{text.files}</h2>
        {#if job.result.outputs?.length}
          <ul class="job-sheet job-list">
            {#each job.result.outputs as output, outputIndex (output)}
              {@const name = output.path.split(/[\\/]/).at(-1) ?? ""}
              <li class="job-row">
                <span class="job-grow">{output.label ?? output.path}</span>
                {#if typeof output.size_bytes === "number"}<span class="job-muted">{bytes(output.size_bytes)}</span>{/if}
                {#if output.label}<code>{output.path}</code>{/if}
                {#if openViewer && viewerFormat(name) && job.status !== "queued" && job.status !== "running"}
                  <ViewerButton entry={{ source: "result", jobId: job.id, outputIndex, name }} open={openViewer} />
                {/if}
              </li>
            {/each}
          </ul>
        {:else}
          <p class="job-muted">{text.noFiles}</p>
        {/if}
      </section>
      {#if job.result.warnings?.length}
        <section class="job-section">
          <h2>{text.warnings}</h2>
          <ul class="job-sheet job-list">
            {#each job.result.warnings as warning (warning)}
              <li>
                {warning.message ?? text.unknownDiagnostic}
                {#if warning.code}<code>{warning.code}</code>{/if}
              </li>
            {/each}
          </ul>
        </section>
      {/if}
    {:else}
      <p class="job-muted">{text.unavailableResult}</p>
    {/if}
    <section class="job-section">
      <h2>{text.outcome}</h2>
      {#if diagnostic}<p>{diagnostic.message ?? text.unknownDiagnostic} {#if diagnostic.code}<code>{diagnostic.code}</code>{/if}</p>{/if}
      <JobLog {id} {api} />
      {#if job.rerun_of}<p><a href={jobHref(job.rerun_of)}>{text.previousJob}</a></p>{/if}
    </section>
  {/if}
</div>
{/if}
