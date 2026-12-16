<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
  import { chromosomeRows, ystrRows } from "./compact-results.ts";

  let { op, details }: { op: string; details?: Record<string, unknown> } = $props();
  const chromosomes = $derived(op === "inspect" ? chromosomeRows(details) : []);
  const markers = $derived(op === "lineage/y-str" ? ystrRows(details) : []);
  const caption = $derived(message(chromosomes.length ? "next.coverage.chromosomes" : "next.recipe.markerEvidence"));
  const unknown = $derived(message("next.coverage.notMeasured"));
  const headers = $derived(
    chromosomes.length
      ? [
          { label: message("next.coverage.chromosome"), num: false },
          { label: message("next.coverage.mapped"), num: true },
          { label: message("next.coverage.meanDepth"), num: true },
          { label: message("next.coverage.breadth"), num: true },
        ]
      : [
          { label: message("next.recipe.marker"), num: false },
          { label: message("next.recipe.repeatValue"), num: false },
          { label: message("next.recipe.markerSupport"), num: true },
          { label: message("next.recipe.markerStatus"), num: false },
        ]
  );
</script>

{#if chromosomes.length || markers.length}
  <!-- svelte-ignore a11y_no_noninteractive_tabindex (wide evidence table needs keyboard scrolling) -->
  <div class="table-scroll" role="region" tabindex="0" aria-label={caption}>
    <table class="data-table">
      <caption>{caption}</caption>
      <thead>
        <tr>
          {#each headers as { label, num } (label)}<th scope="col" class:num>{label}</th>{/each}
        </tr>
      </thead>
      <tbody>
        {#each chromosomes as row, index (index)}
          <tr>
            <th scope="row">{row.name}</th>
            <td class="num">{row.mapped === undefined ? unknown : formatNumber(row.mapped)}</td>
            <td class="num">{row.depth === undefined ? unknown : `${formatNumber(row.depth)}×`}</td>
            <td class="num">
              {row.breadth === undefined
                ? unknown
                : formatNumber(row.breadth / 100, { style: "percent", maximumFractionDigits: 2 })}
            </td>
          </tr>
        {/each}
        {#each markers as row, index (index)}
          <tr>
            <th scope="row">{row.marker}</th>
            <td>
              {row.value ?? unknown}
              {#if row.value !== undefined && !row.verified}<small>
                  {message("next.recipe.unverifiedRepeat")}
                </small>{/if}
            </td>
            <td class="num">{row.support === undefined ? unknown : formatNumber(row.support)}</td>
            <td>{row.status}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{/if}

<style>
  caption {
    padding: var(--sp-2);
    font-weight: 650;
    text-align: start;
  }
  small {
    display: block;
    color: var(--c-text-2);
  }
</style>
