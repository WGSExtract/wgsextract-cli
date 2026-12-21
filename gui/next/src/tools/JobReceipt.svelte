<script lang="ts">
  import { message } from "../locale.ts";
  import { jobHref } from "../jobs/format.ts";
  import { onMount } from "svelte";
  import { ArrowRight } from "@lucide/svelte";
  import ArtifactReader from "./ArtifactReader.svelte";
  import Status from "../components/Status.svelte";
  import { formatValue, humanKey } from "./result-values.ts";
  import { active, type Job, type JobsApi } from "../jobs/api.ts";
  import { sharedJobsStore } from "../jobs/store.svelte.ts";
  import { pollWhileVisible } from "../poll-visible.ts";
  import JobFailure from "../jobs/JobFailure.svelte";
  import ResultFiles from "../jobs/ResultFiles.svelte";
  import JobCoverage from "../coverage/JobCoverage.svelte";
  import RecipeOutcome from "./RecipeOutcome.svelte";
  import { inspectionFacts, resultReader, verifiedReceipt } from "./result-readers.ts";
  import type { OpenViewer } from "../routes/access/viewer.ts";

  let {
    id,
    op,
    api,
    openViewer,
    reader = false,
    dryRun = false,
  }: { id: string; op: string; api: JobsApi; openViewer?: OpenViewer; reader?: boolean; dryRun?: boolean } = $props();
  const jobsStore = sharedJobsStore();
  let job = $state<Job>();
  let loadState = $state<"loading" | "failure" | "ready">("loading");
  const scope = new AbortController();
  const outcome = $derived(resultReader(op));
  const facts = $derived(inspectionFacts(job?.result?.metrics, job?.result?.details));

  async function load(signal: AbortSignal = scope.signal): Promise<boolean> {
    try {
      const loaded = await api.get(id, signal);
      if (signal.aborted) return false;
      if (!verifiedReceipt(loaded, id, op)) {
        job = undefined;
        loadState = "failure";
        return false;
      }
      job = loaded;
      loadState = "ready";
      return active(loaded);
    } catch {
      if (!signal.aborted) loadState = "failure";
      return false;
    }
  }

  onMount(() => {
    let stopPoll: (() => void) | undefined;
    let unsubStore: (() => void) | undefined;
    if (jobsStore) {
      void load();
      unsubStore = jobsStore.subscribeJob(id, {
        onStatus(status) {
          if (status !== "queued" && status !== "running" && status !== "cancelling") {
            void load();
          }
        },
        onSnapshot(snapshotJob) {
          if (snapshotJob && snapshotJob.op === op && !active(snapshotJob) && (!job || active(job))) {
            void load();
          }
        },
      });
    } else {
      stopPoll = pollWhileVisible(async (signal) => ((await load(signal)) ? 1500 : null), 1500, {
        signal: scope.signal,
      });
    }
    return () => {
      scope.abort();
      unsubStore?.();
      stopPoll?.();
    };
  });
</script>

<section
  class="sheet sheet-pad tool-receipt"
  aria-label={dryRun
    ? message("next.ui.tools.jobReceipt.dry-run-receipt")
    : message("next.ui.tools.jobReceipt.job-receipt")}
>
  <h3>
    {dryRun
      ? message("next.ui.tools.jobReceipt.dry-run")
      : job?.status === "succeeded"
        ? message("next.ui.tools.jobReceipt.result-saved")
        : message("next.ui.tools.jobReceipt.job-receipt")}
  </h3>
  {#if loadState === "loading"}
    <p role="status">{message("next.ui.tools.jobReceipt.reading-job-status")}</p>
  {:else if loadState === "failure"}
    <p role="alert">{message("next.ui.tools.jobReceipt.this-job-receipt-is-unavailable-or")}</p>
    <button class="ui-button" type="button" onclick={() => void load()}>
      {message("next.ui.tools.jobReceipt.refresh-status")}
    </button>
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
        {humanKey(job.status)}
      </Status>
    </p>
    {#if job.status === "failed" || job.status === "interrupted"}<JobFailure {job} inline />{/if}
  {/if}
  <a class="ui-button" data-kind="primary" href={jobHref(id)}>
    {dryRun ? message("next.ui.tools.jobReceipt.view-dry-run") : message("next.ui.tools.jobReceipt.view-job")}
    <ArrowRight size={16} aria-hidden="true" />
  </a>
  {#if reader && job?.status === "succeeded" && outcome}
    <RecipeOutcome {job} />
    {#if outcome.artifact === "report" || (outcome.artifact === "variants" && job.result?.outputs?.some(({ role }) => role === "variant_database"))}
      <ArtifactReader {id} kind={outcome.artifact} />
    {:else if outcome.artifact === "variants"}
      <p>{message("next.recipe.noVariantIndex")}</p>
    {:else if outcome.coverage}
      <JobCoverage {id} {api} {job} />
    {:else if outcome.inspection}
      <h4>
        {message(
          op === "library/facts" || op.startsWith("library/facts/")
            ? "next.recipe.sampleFacts"
            : "next.recipe.fileFacts"
        )}
      </h4>
      {#if facts.length}
        <dl>
          {#each facts as [key, value] (key)}<div>
              <dt>{humanKey(key)}</dt>
              <dd>{formatValue(value)}</dd>
            </div>{/each}
        </dl>
      {:else}<p>{message("next.ui.tools.jobReceipt.no-summary-facts-reported")}</p>{/if}
      {#if job.result?.details}
        <details class="tool-disclosure">
          <summary>{message("next.ui.tools.jobReceipt.all-reported-details")}</summary>
          <pre>{JSON.stringify(job.result.details, null, 2)}</pre>
        </details>
      {/if}
      {#if job.result?.outputs?.length}<ResultFiles {job} {api} {openViewer} demo={false} />{/if}
      {#if job.result?.warnings?.some(({ message }) => message)}
        <details class="tool-disclosure">
          <summary>{message("next.recipe.resultWarnings")}</summary>
          <ul>
            {#each job.result.warnings as warning, index (index)}
              {#if warning.message}<li>{warning.message}</li>{/if}
            {/each}
          </ul>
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
    margin: 8px 0 10px;
    padding: 10px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    background: var(--c-surface-2);
    color: var(--c-text);
    font-size: 12px;
    overflow: auto;
  }
</style>
