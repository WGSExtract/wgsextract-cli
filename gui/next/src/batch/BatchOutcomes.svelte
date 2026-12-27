<script lang="ts">
  import { libraryRepairContext } from "../tools/context.ts";
  import { message } from "../locale.ts";
  import { untrack, type Snippet } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import Avatar from "../components/Avatar.svelte";
  import JobFailure from "../jobs/JobFailure.svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { jobHref } from "../jobs/format.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { historicYResultNotice, yResultForceNote, type YResultJob } from "../sample-sex.ts";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import { resultHeadline } from "../jobs/result-headline.ts";
  import { lookupJob } from "../tools/api.ts";
  import type { BatchOutcome } from "./run.svelte.ts";
  import { batchText as t } from "./strings.ts";

  let {
    outcomes,
    succeeded,
    people,
    unassigned = [],
    action,
  }: {
    outcomes: BatchOutcome[];
    succeeded: number;
    people: Person[];
    unassigned?: GenomeFile[];
    action?: Snippet<[BatchOutcome]>;
  } = $props();
  const wording = $derived({
    waiting: message("next.batch.state.waiting"),
    queued: message("next.jobs.status.queued"),
    running: message("next.jobs.status.running"),
    succeeded: message("next.jobs.status.succeeded"),
    failed: message("next.batch.state.failed"),
    uncertain: message("next.batch.state.uncertain"),
    cancelled: t.cancelled,
  });
  const reports = new SvelteMap<string, { headline?: string; yCall?: string; job?: YResultJob }>();
  let expanded = $state(false);
  $effect(() => {
    if (!expanded) return;
    const finished = outcomes.filter(({ state, jobId, item }) => state === "succeeded" && jobId && item.resultHref);
    const controller = new AbortController();
    void (async () => {
      for (const { jobId, job } of finished) {
        if (controller.signal.aborted) return;
        if (!jobId || untrack(() => reports.has(jobId))) continue;
        const headline = resultHeadline(job);
        const saved = headline
          ? undefined
          : await lookupJob(jobId, AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)])).catch(
              () => undefined
            );
        if (
          !controller.signal.aborted &&
          (headline || (saved?.id === jobId && saved.op === job?.op && saved.status === "succeeded"))
        ) {
          const result = headline ? job : saved;
          const metrics = result?.result?.metrics;
          const yCall =
            job?.op === "lineage/y" && typeof metrics?.haplogroup === "string" ? metrics.haplogroup : undefined;
          reports.set(jobId, { headline: headline ?? resultHeadline(saved), yCall, job: result });
        }
      }
    })();
    return () => controller.abort();
  });
</script>

<details
  class="batch-outcomes"
  ontoggle={(event) => {
    expanded = event.currentTarget.open;
  }}
>
  <summary>
    {message("next.ui.batch.batchOutcomes.batch-results")}
    {succeeded}
    {message("next.ui.batch.batchOutcomes.of")}
    {outcomes.length}
    {message("next.ui.batch.batchOutcomes.finished")}
  </summary>
  <ul>
    {#each outcomes as outcome (outcome.item.id)}
      {@const report = outcome.jobId ? reports.get(outcome.jobId) : undefined}
      {@const person = people.find(({ id }) => id === outcome.item.person?.id)}
      {@const displayPerson = person ?? outcome.item.person}
      {@const job = report?.job ?? outcome.job}
      {@const input =
        outcome.item.eligibility.kind === "eligible"
          ? (outcome.item.eligibility.params.vcf_input ?? outcome.item.eligibility.params.input)
          : undefined}
      {@const file =
        typeof input === "string"
          ? (person?.files ?? unassigned).find((entry) => (entry.location ?? entry.path) === input)
          : undefined}
      {@const repairContext = libraryRepairContext(
        {
          repair: outcome.job?.error?.repair ?? outcome.job?.result?.error?.repair ?? outcome.diagnostic?.repair,
          path: outcome.diagnostic?.path ?? (typeof input === "string" ? input : undefined),
        },
        people,
        unassigned
      )}
      {@const historic = outcome.state === "succeeded" && job && historicYResultNotice(job, person, file)}
      <li>
        <div>
          <strong class="filename">{outcome.item.label}</strong>
          <div class="outcome-meta">
            {#if displayPerson}
              <Avatar person={displayPerson} size={64} class="batch-avatar" />
              <span>{displayPerson.name} · {wording[outcome.state]}</span>
            {:else}
              <span>{wording[outcome.state]}</span>
            {/if}
          </div>
          {#if outcome.state === "succeeded" && report}
            {#if report.yCall}<YHaplogroup
                value={report.yCall}
                note={yResultForceNote(job)}
                metrics={job?.result?.metrics}
                mode="compact"
              />
            {:else if report.headline}<div><bdi>{report.headline}</bdi></div>{/if}
          {/if}
          {#if historic}<div>{historic}</div>{/if}
          {#if outcome.state === "failed" && outcome.job}
            <JobFailure job={outcome.job} {repairContext} inline />
          {:else if outcome.state === "failed" && (outcome.diagnostic || outcome.reason)}
            <FailureNotice
              {repairContext}
              diagnostic={outcome.diagnostic ?? { message: outcome.reason }}
              op={outcome.item.eligibility.kind === "eligible" ? outcome.item.eligibility.op : ""}
              fallback={outcome.reason}
              inline
            />
          {:else if outcome.reason}<div>{outcome.reason}</div>{/if}
        </div>
        {#if outcome.jobId}
          {@const result = outcome.state === "succeeded" && outcome.item.resultHref}
          <a class="ui-button" data-size="small" href={result ? result(outcome.jobId) : jobHref(outcome.jobId)}>
            {result ? t.viewResult : message("next.context.viewJob")}
          </a>
        {/if}
        {@render action?.(outcome)}
      </li>
    {/each}
  </ul>
</details>

<style>
  .batch-outcomes {
    margin-block: 0 var(--sp-4);
  }
  summary {
    cursor: pointer;
  }
  ul {
    padding: 0;
    margin: 6px 0 0;
    list-style: none;
  }
  li {
    border-block-start: 1px solid var(--c-border);
    padding-block: 6px;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 4px 12px;
  }
  li > div {
    flex: 1 1 35ch;
    overflow-wrap: anywhere;
  }
  li > div > div {
    color: var(--c-text-2);
  }
  .outcome-meta {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .outcome-meta :global(.batch-avatar) {
    width: 22px;
    height: 22px;
    font-weight: 650;
  }
</style>
