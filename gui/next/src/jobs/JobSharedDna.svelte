<script lang="ts">
  import { onMount } from "svelte";
  import Avatar from "../components/Avatar.svelte";
  import { formatList, formatNumber, message } from "../locale.ts";
  import type { Person } from "../library.ts";
  import { learnHref } from "../routes/learn/routes.ts";
  import type { Job, JobsApi } from "./api.ts";
  import { chromosomeLabel, sharedDna, sharedDnaPeople } from "./shared-dna.ts";
  import SharedDnaChart from "./SharedDnaChart.svelte";
  import { fileName } from "./subjects.ts";

  const shortList = 12;
  let { job, api, people }: { job: Job; api: JobsApi; people: Person[] } = $props();
  let saved = $state.raw<{ segments?: string; summary?: unknown }>();
  let loading = $state(true);
  let showAll = $state(false);
  const result = $derived(sharedDna(saved));
  const owners = $derived(sharedDnaPeople(result?.inputs ?? [], people));
  const linear = $derived(result?.cmModel === "linear");
  const method = $derived(
    linear
      ? message("next.sharedDna.method.linear")
      : result?.cmModel && message("next.sharedDna.method.other", { method: result.cmModel })
  );
  const builds: Readonly<Record<string, string>> = { hg19: "GRCh37", hg38: "GRCh38", t2t: "T2T-CHM13" };
  const limits = $derived(
    result &&
      formatList(
        [
          result.limits.cm && message("next.sharedDna.cm", { cm: number(result.limits.cm) }),
          result.limits.mb && message("next.sharedDna.mb", { mb: number(result.limits.mb) }),
          result.limits.snps && message("next.sharedDna.positionCount", { count: number(result.limits.snps, 0) }),
        ].filter((value): value is string => Boolean(value))
      )
  );

  onMount(() => {
    const controller = new AbortController();
    void api
      .sharedDna(job.id, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) saved = value;
      })
      .catch(() => {
        /* The original files remain available separately. */
      })
      .finally(() => {
        if (!controller.signal.aborted) loading = false;
      });
    return () => controller.abort();
  });

  function number(value: number, maximumFractionDigits = 1) {
    return formatNumber(value, { maximumFractionDigits });
  }
  const mb = (value: number) => message("next.sharedDna.mb", { mb: number(value) });
  const kb = (value: number) => message("next.sharedDna.kb", { kb: number(value / 1000) });
  const position = (value: number) => formatNumber(value / 1e6, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
</script>

<section class="job-section shared-dna" aria-labelledby="shared-dna-title">
  <h2 id="shared-dna-title">{message("next.sharedDna.title")}</h2>
  <p>{message("next.sharedDna.intro")}</p>
  {#if loading}
    <p class="job-muted" role="status">{message("next.sharedDna.loading")}</p>
  {:else if !result}
    <p class="job-muted">{message("next.sharedDna.unavailable")}</p>
  {:else}
    <ul class="pair" role="list" aria-label={message("next.sharedDna.people")}>
      {#each result.inputs as input, index (index)}
        {@const person = owners[index]}
        <li>
          {#if person}<Avatar {person} size={64} class="pair-avatar" />{/if}
          <span>
            {#if person}<strong><bdi>{person.name}</bdi></strong>{/if}
            {#if input.path}<small><bdi>{fileName(input.path)}</bdi></small>{/if}
          </span>
        </li>
      {/each}
    </ul>
    <dl class="sheet sheet-pad facts">
      <div class="lead">
        <dt>{message("next.sharedDna.total")}</dt>
        <dd>
          {message("next.sharedDna.cm", { cm: number(result.cm) })}
          {#if method}<small>{method}</small>{/if}
        </dd>
      </div>
      <div>
        <dt>{message("next.sharedDna.segments")}</dt>
        <dd>
          {formatNumber(result.segments.length)}
          {#if result.segments[0]}<small>
              {message("next.sharedDna.longest", { cm: number(result.segments[0].cm) })}
            </small>{/if}
        </dd>
      </div>
      <div>
        <dt>{message("next.sharedDna.length")}</dt>
        <dd>{mb(result.mb)}</dd>
      </div>
      <div>
        <dt>{message("next.sharedDna.compared")}</dt>
        <dd>
          {formatNumber(result.called)}
          {#if result.unknown}<small>
              {message("next.sharedDna.unknown", { count: formatNumber(result.unknown) })}
            </small>{/if}
        </dd>
      </div>
      {#if result.chromatoMb !== undefined}
        <div>
          <dt>{message("next.sharedDna.chromato")}</dt>
          <dd>{mb(result.chromatoMb)}<small>{message("next.sharedDna.chromatoNote")}</small></dd>
        </div>
      {/if}
    </dl>
    <p>{message("next.sharedDna.noRelationship")}</p>
    {#if result.inputs.some(({ microarray }) => microarray)}<p>{message("next.sharedDna.microarrayNote")}</p>{/if}

    {#if result.chromosomes.length}<SharedDnaChart chromosomes={result.chromosomes} />{/if}

    <h3 id="shared-dna-segments">{message("next.sharedDna.sharedSegments")}</h3>
    {#if result.segments.length}
      <div class="sheet">
        <table class="data-table segments" aria-labelledby="shared-dna-segments">
          <thead>
            <tr>
              <th scope="col">{message("next.sharedDna.chromosome")}</th>
              <th scope="col" class="num">{message("next.sharedDna.start")}</th>
              <th scope="col" class="num">{message("next.sharedDna.end")}</th>
              <th scope="col" class="num">{message("next.sharedDna.cmColumn")}</th>
              <th scope="col" class="num positions">{message("next.sharedDna.positions")}</th>
            </tr>
          </thead>
          <tbody>
            {#each showAll ? result.segments : result.segments.slice(0, shortList) as segment (`${segment.chromosome}:${segment.start}`)}
              <tr>
                <th scope="row">{chromosomeLabel(segment.chromosome)}</th>
                <td class="num">{position(segment.start - 1)}</td>
                <td class="num">{position(segment.end)}</td>
                <td class="num">{position(segment.cm * 1e6)}</td>
                <td class="num positions">{formatNumber(segment.positions)}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
      {#if !showAll && result.segments.length > shortList}
        <button type="button" class="ui-button show-all" onclick={() => (showAll = true)}>
          {message("next.sharedDna.showAll", { count: formatNumber(result.segments.length) })}
        </button>
      {/if}
    {:else}
      <p class="job-muted">{message("next.sharedDna.none")}</p>
    {/if}

    <div class="help">
      <details>
        <summary>{message("next.sharedDna.how")}</summary>
        {#if linear}<p>{message("next.sharedDna.linearHelp")}</p>{/if}
        <p>{message("next.sharedDna.edges")}</p>
        <dl class="settings">
          {#if limits}
            <div>
              <dt>{message("next.sharedDna.smallest")}</dt>
              <dd>{limits}</dd>
            </div>
          {/if}
          {#if result.limits.block}
            <div>
              <dt>{message("next.sharedDna.block")}</dt>
              <dd>{kb(result.limits.block)}</dd>
            </div>
          {/if}
          {#if result.limits.gap}
            <div>
              <dt>{message("next.sharedDna.gap")}</dt>
              <dd>{kb(result.limits.gap)}</dd>
            </div>
          {/if}
          {#if result.build}
            <div>
              <dt>{message("next.sharedDna.build")}</dt>
              <dd>{builds[result.build] ?? result.build}</dd>
            </div>
          {/if}
        </dl>
      </details>
      <a href={learnHref("ancestry", "relatives")}>{message("next.learn.lesson.ancestry.title")}</a>
    </div>
  {/if}
</section>

<style>
  .shared-dna {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--sp-2);
  }
  .shared-dna > :is(h2, h3, p) {
    margin: 0;
  }
  .shared-dna > h3 {
    margin-block-start: var(--sp-3);
    font-size: inherit;
  }
  .shared-dna p,
  .help dt {
    max-inline-size: none;
    color: var(--c-text-2);
  }
  .pair {
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-2) var(--sp-4);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .pair li {
    display: flex;
    align-items: center;
    gap: 8px;
    min-inline-size: 0;
    overflow-wrap: anywhere;
  }
  .pair :global(.pair-avatar) {
    width: 28px;
    height: 28px;
    font-weight: 650;
  }
  small {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    font-weight: 400;
  }
  .facts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 8.5rem), 1fr));
    gap: var(--sp-3) var(--sp-4);
    margin: 0;
    font-variant-numeric: tabular-nums;
  }
  .facts dt {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  dd {
    margin: 0;
  }
  .facts dd {
    font-weight: 600;
  }
  .segments {
    font-variant-numeric: tabular-nums;
  }
  .show-all {
    justify-self: start;
  }
  .help summary {
    inline-size: fit-content;
    cursor: pointer;
  }
  .help p {
    margin-block: var(--sp-2);
  }
  .help a {
    color: var(--c-primary);
  }
  .settings {
    display: grid;
    gap: var(--sp-1);
    margin: 0 0 var(--sp-2);
  }
  .settings div {
    display: flex;
    flex-wrap: wrap;
    gap: 0 var(--sp-2);
  }
  @media (max-width: 600px) {
    .positions {
      display: none;
    }
    .segments :is(th, td) {
      padding-inline: 8px;
    }
  }
</style>
