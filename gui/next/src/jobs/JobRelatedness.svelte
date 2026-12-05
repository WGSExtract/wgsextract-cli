<script lang="ts">
  import { onMount } from "svelte";
  import { formatNumber, message } from "../locale.ts";
  import type { Person } from "../library.ts";
  import { learnHref } from "../routes/learn/routes.ts";
  import type { Job, JobsApi } from "./api.ts";
  import { relatednessPairs, relatednessPeople, relatednessSamples, relatednessSex } from "./relatedness.ts";
  import RelatednessSamples from "./RelatednessSamples.svelte";

  let { job, api, people }: { job: Job; api: JobsApi; people: Person[] } = $props();
  let tables = $state<{ pairs?: string; samples?: string }>();
  let loading = $state(true);
  const samples = $derived(relatednessSamples(tables?.samples));
  const pairs = $derived(relatednessPairs(tables?.pairs, samples));
  const ids = $derived(new Set(pairs?.flatMap(({ a, b }) => [a, b])));
  const subjects = $derived(
    relatednessPeople(
      [
        ...(samples ?? []),
        ...[...ids].filter((id) => !samples?.some((sample) => sample.id === id)).map((id) => ({ id })),
      ],
      people,
      job.inputs?.paths ?? job.result?.inputs?.map(({ path }) => path) ?? []
    )
  );
  const showExpected = $derived(pairs?.some(({ expected }) => expected !== undefined));
  const showConcordance = $derived(pairs?.some(({ concordance }) => concordance !== undefined));
  const hasMismatch = $derived(pairs?.some(({ mismatch }) => mismatch));
  const checks = $derived(
    samples?.map((sample) => {
      const subject = subjects.get(sample.id);
      const evidence = subject?.person.sex_evidence;
      const fileEvidence = subject?.file.sex_evidence;
      const declared = evidence?.declared ? evidence : fileEvidence?.declared ? fileEvidence : undefined;
      const recorded =
        relatednessSex(declared?.value) ??
        sample.recordedSex ??
        relatednessSex(fileEvidence?.value ?? subject?.file.sex ?? evidence?.value);
      return { ...sample, name: subject?.person.name, recorded };
    })
  );
  const labels = $derived({
    same: message("next.relatedness.same"),
    parent: message("next.relatedness.parent"),
    siblings: message("next.relatedness.siblings"),
    second: message("next.relatedness.second"),
    third: message("next.relatedness.third"),
    unrelated: message("next.relatedness.unrelated"),
    lowSites: message("next.relatedness.lowSites"),
    calledOnly: message("next.relatedness.calledOnly"),
    unknown: message("next.coverage.notMeasured"),
  });

  onMount(() => {
    const controller = new AbortController();
    void api
      .relatedness(job.id, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) tables = value;
      })
      .catch(() => {
        /* The original files remain available separately. */
      })
      .finally(() => {
        if (!controller.signal.aborted) loading = false;
      });
    return () => controller.abort();
  });

  function metric(value?: number, maximumFractionDigits = 0) {
    return value === undefined ? "—" : formatNumber(value, { maximumFractionDigits });
  }
</script>

{#snippet sample(id: string)}
  {@const name = subjects.get(id)?.person.name}
  <span>
    {name ?? id}{#if name && name !== id}<small>{id}</small>{/if}
  </span>
{/snippet}

<section class="job-section relatedness" aria-labelledby="relatedness-title">
  <h2 id="relatedness-title">{message("next.relatedness.title")}</h2>
  <p class="intro">{message("next.relatedness.intro")}</p>
  {#if loading}
    <p class="job-muted" role="status">{message("next.relatedness.loading")}</p>
  {:else if !pairs}
    <p class="job-muted">{message("next.relatedness.unavailable")}</p>
  {:else if !pairs.length}
    <p class="job-muted">{message("next.relatedness.noPairs")}</p>
  {:else}
    {#if hasMismatch}<p class="review-note">{message("next.relatedness.mismatchNote")}</p>{/if}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (keyboard scrolling for wide evidence tables) -->
    <div class="sheet table-scroll" role="region" tabindex="0" aria-label={message("next.relatedness.pairs")}>
      <table class="data-table pairs">
        <thead>
          <tr>
            <th scope="col">{message("next.relatedness.pair")}</th>
            <th scope="col">{message("next.relatedness.estimate")}</th>
            <th scope="col">{message("next.relatedness.coefficient")}</th>
            {#if showExpected}<th scope="col">{message("next.relatedness.expected")}</th>{/if}
            <th scope="col" class="num">IBS0</th>
            <th scope="col" class="num">IBS2</th>
            <th scope="col">{message("next.relatedness.sites")}</th>
            {#if showConcordance}<th scope="col">{message("next.relatedness.concordance")}</th>{/if}
          </tr>
        </thead>
        <tbody>
          {#each pairs as pair, index (index)}
            <tr>
              <th scope="row" class="names">
                {@render sample(pair.a)}
                {@render sample(pair.b)}
              </th>
              <td>
                <strong>{labels[pair.estimate]}</strong>
                {#if pair.estimate === "third"}<small>{message("next.relatedness.distant")}</small>{/if}
              </td>
              <td class="coefficient">
                {metric(pair.coefficient, 3)}
                {#if pair.coefficient !== undefined}
                  <span class="track" aria-hidden="true">
                    <span style:width={`${Math.min(1, Math.max(0, pair.coefficient)) * 100}%`}></span>
                  </span>
                {/if}
              </td>
              {#if showExpected}
                <td>
                  {metric(pair.expected, 3)}
                  {#if pair.expected !== undefined}<small class:review={pair.mismatch}>
                      {pair.mismatch
                        ? message("next.relatedness.mismatch")
                        : pair.compared
                          ? message("next.relatedness.matches")
                          : message("next.relatedness.inconclusive")}
                    </small>{/if}
                </td>
              {/if}
              <td class="num">{metric(pair.ibs0)}</td>
              <td class="num">{metric(pair.ibs2)}</td>
              <td class="num">{metric(pair.sites)}</td>
              {#if showConcordance}<td class="num">{metric(pair.concordance, 3)}</td>{/if}
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
  {#if checks?.length}<RelatednessSamples {checks} />{/if}
  <div class="help">
    <details>
      <summary>{message("next.relatedness.method")}</summary>
      <p>{message("next.relatedness.thresholds")}</p>
      <p>{message("next.relatedness.ibs")}</p>
      {#if showExpected}<p>{message("next.relatedness.expectedMethod")}</p>{/if}
    </details>
    <a href={learnHref("ancestry", "relatives")}>{message("next.learn.lesson.ancestry.title")}</a>
  </div>
</section>

<style>
  .relatedness {
    display: grid;
    gap: var(--sp-2);
  }
  .relatedness :is(h2, p) {
    margin: 0;
  }
  .intro,
  .help p {
    max-inline-size: 75ch;
    color: var(--c-text-2);
  }
  .review-note {
    font-weight: 600;
    color: var(--c-warn);
  }
  .pairs {
    font-variant-numeric: tabular-nums;
  }
  .pairs tbody :is(th, td) {
    vertical-align: top;
  }
  .names {
    min-inline-size: 9rem;
    max-inline-size: 18rem;
    overflow-wrap: anywhere;
    color: var(--c-text);
  }
  .names > span,
  small {
    display: block;
  }
  .names > span + span {
    margin-block-start: 0.25rem;
  }
  small {
    color: var(--c-text-2);
    font-weight: 400;
  }
  .review {
    font-weight: 700;
    color: var(--c-warn);
  }
  .coefficient {
    min-inline-size: 6.25rem;
  }
  .track {
    margin-block-start: 0.3rem;
    display: block;
    block-size: 0.3rem;
    border-radius: var(--r-xs);
    background: var(--c-surface-3);
  }
  .track span {
    display: block;
    block-size: 100%;
    border-radius: inherit;
    background: var(--c-primary);
  }
  .help summary {
    width: fit-content;
    cursor: pointer;
  }
  .help p {
    margin-block: var(--sp-2);
  }
  .help a {
    color: var(--c-primary);
  }
</style>
