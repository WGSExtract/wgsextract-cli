<script lang="ts">
  import { onMount } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import Avatar from "../components/Avatar.svelte";
  import { formatNumber, message } from "../locale.ts";
  import type { Person } from "../library.ts";
  import { learnHref } from "../routes/learn/routes.ts";
  import { sharedDnaHref } from "../tasks/multi-person.ts";
  import type { Job, JobsApi } from "./api.ts";
  import { relatednessPairs, relatednessPeople, relatednessSamples, relatednessSex } from "./relatedness.ts";
  import RelatednessSamples from "./RelatednessSamples.svelte";

  let { job, api, people }: { job: Job; api: JobsApi; people: Person[] } = $props();
  let tables = $state<{ pairs?: string; samples?: string }>();
  let loading = $state(true);
  const compact = new MediaQuery("(max-width: 800px)");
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
      return { ...sample, name: subject?.person.name, person: subject?.person, recorded };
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
  {@const matched = subjects.get(id)?.person}
  {@const name = matched?.name}
  <span class="sample-identity">
    {#if matched}<Avatar person={matched} size={64} class="sample-avatar" />{/if}
    <span>
      <bdi>{name ?? id}</bdi>{#if name && name !== id}<small><bdi>{id}</bdi></small>{/if}
    </span>
  </span>
{/snippet}

{#snippet relationship(estimate: keyof typeof labels)}
  <strong>{labels[estimate]}</strong>
  {#if estimate === "third"}<small>{message("next.relatedness.distant")}</small>{/if}
{/snippet}

{#snippet sharedDna(pair: NonNullable<typeof pairs>[number])}
  {@const both = [pair.a, pair.b].flatMap((id) => subjects.get(id)?.person ?? [])}
  {@const href = sharedDnaHref(both)}
  {#if href}
    <a
      class="shared-dna"
      {href}
      aria-label={message("next.relatedness.sharedDnaFor", { a: both[0]?.name ?? "", b: both[1]?.name ?? "" })}
    >
      {message("next.relatedness.sharedDna")}
    </a>
  {/if}
{/snippet}

{#snippet coefficient(value?: number)}
  {metric(value, 3)}
  {#if value !== undefined}
    <span class="track" aria-hidden="true">
      <span style:width={`${Math.min(1, Math.max(0, value)) * 100}%`}></span>
    </span>
  {/if}
{/snippet}

{#snippet expected(pair: NonNullable<typeof pairs>[number])}
  {metric(pair.expected, 3)}
  {#if pair.expected !== undefined}<small class:review={pair.mismatch}>
      {pair.mismatch
        ? message("next.relatedness.mismatch")
        : pair.compared
          ? message("next.relatedness.matches")
          : message("next.relatedness.inconclusive")}
    </small>{/if}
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
    {#if !compact.current}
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
              <th scope="col" class="num">{message("next.relatedness.sites")}</th>
              {#if showConcordance}<th scope="col" class="num">{message("next.relatedness.concordance")}</th>{/if}
            </tr>
          </thead>
          <tbody>
            {#each pairs as pair, index (index)}
              <tr>
                <th scope="row" class="names">
                  {@render sample(pair.a)}
                  {@render sample(pair.b)}
                </th>
                <td>{@render relationship(pair.estimate)}{@render sharedDna(pair)}</td>
                <td class="coefficient">{@render coefficient(pair.coefficient)}</td>
                {#if showExpected}
                  <td>{@render expected(pair)}</td>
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
    {:else}
      <section aria-label={message("next.relatedness.pairs")}>
        <ul class="pair-list" role="list">
          {#each pairs as pair, index (index)}
            <li class="sheet pair-card">
              <div class="names">
                {@render sample(pair.a)}
                {@render sample(pair.b)}
              </div>
              <h3 class="relationship">{@render relationship(pair.estimate)}</h3>
              {@render sharedDna(pair)}
              <dl class="pair-metrics">
                <div class="pair-relatedness">
                  <dt>{message("next.relatedness.coefficient")}</dt>
                  <dd>{@render coefficient(pair.coefficient)}</dd>
                </div>
                <div>
                  <dt>IBS0</dt>
                  <dd>{metric(pair.ibs0)}</dd>
                </div>
                <div>
                  <dt>IBS2</dt>
                  <dd>{metric(pair.ibs2)}</dd>
                </div>
                <div>
                  <dt>{message("next.relatedness.sites")}</dt>
                  <dd>{metric(pair.sites)}</dd>
                </div>
                {#if pair.expected !== undefined}
                  <div>
                    <dt>{message("next.relatedness.expected")}</dt>
                    <dd>{@render expected(pair)}</dd>
                  </div>
                {/if}
                {#if pair.concordance !== undefined}
                  <div>
                    <dt>{message("next.relatedness.concordance")}</dt>
                    <dd>{metric(pair.concordance, 3)}</dd>
                  </div>
                {/if}
              </dl>
            </li>
          {/each}
        </ul>
      </section>
    {/if}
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
    grid-template-columns: minmax(0, 1fr);
    gap: var(--sp-2);
  }
  .relatedness :is(h2, p) {
    margin: 0;
  }
  .intro,
  .help p {
    max-width: none;
    max-inline-size: none;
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
  .pairs .names {
    min-inline-size: 9rem;
    max-inline-size: 18rem;
    color: var(--c-text);
  }
  .pairs :is(th, td) {
    overflow-wrap: normal;
  }
  .names > span,
  small {
    display: block;
  }
  .names > .sample-identity {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .sample-identity :global(.sample-avatar) {
    width: 22px;
    height: 22px;
    font-weight: 650;
  }
  .names > span + span {
    margin-block-start: 0.25rem;
  }
  .names bdi {
    overflow-wrap: anywhere;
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
  .pair-list {
    display: grid;
    gap: var(--sp-2);
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .pair-card {
    padding: var(--sp-4);
  }
  .pair-card .names {
    font-weight: 600;
  }
  .relationship {
    font-size: var(--fs-lg);
    margin: var(--sp-3) 0 var(--sp-2);
    text-wrap: pretty;
  }
  .pair-metrics {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: var(--sp-2) var(--sp-3);
    margin: 0;
    overflow-wrap: anywhere;
    font-variant-numeric: tabular-nums;
  }
  .pair-metrics dt {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .pair-metrics dd {
    margin: 0;
    font-weight: 600;
  }
  .pair-relatedness {
    grid-column: 1 / -1;
    margin-block-end: var(--sp-1);
  }
  .pair-relatedness .track {
    max-inline-size: 12rem;
  }
  .help summary {
    width: fit-content;
    cursor: pointer;
  }
  .help p {
    margin-block: var(--sp-2);
  }
  .shared-dna {
    display: block;
    inline-size: fit-content;
    font-size: var(--fs-sm);
  }
  .shared-dna,
  .help a {
    color: var(--c-primary);
  }
</style>
