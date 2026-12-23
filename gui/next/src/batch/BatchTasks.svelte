<script lang="ts">
  import { message } from "../locale.ts";
  import type { Job } from "../jobs/api.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import BatchAnalysisPicker from "./BatchAnalysisPicker.svelte";
  import BatchOutcomes from "./BatchOutcomes.svelte";
  import type { BatchPlan } from "./plan.ts";
  import type { BatchOutcome, createBatchRun } from "./run.svelte.ts";
  import { batchText as t } from "./strings.ts";

  let {
    people,
    unassigned,
    jobs,
    batch,
    confirm,
    openRequest,
  }: {
    people: Person[];
    unassigned: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    batch: ReturnType<typeof createBatchRun>;
    confirm: (plan: BatchPlan, opener: HTMLElement) => void;
    openRequest: number | undefined;
  } = $props();
</script>

{#if people.length}
  <BatchAnalysisPicker {people} {jobs} busy={batch.busy} reserved={batch.isReserved} {confirm} {openRequest} />
{/if}
{#if batch.progress}
  <aside class="notice">
    <strong role="status">{batch.progress.label}</strong>
    <button type="button" class="ui-button" disabled={batch.stopping && !batch.cancelError} onclick={batch.cancel}>
      {t.cancelRemaining}
    </button>
    {#if batch.cancelError}<p role="alert">{batch.cancelError}</p>{/if}
  </aside>
{/if}
{#if batch.outcomes.length}
  <BatchOutcomes outcomes={batch.outcomes} succeeded={batch.succeeded} {people} {unassigned}>
    {#snippet action(outcome: BatchOutcome)}
      {#if batch.canRetry(outcome.item)}
        <button type="button" class="ui-button" data-size="small" onclick={() => batch.retry(outcome.item)}>
          {message("next.ui.routes.libraryPage.retry-submission")}
        </button>
      {/if}
    {/snippet}
  </BatchOutcomes>
{/if}
