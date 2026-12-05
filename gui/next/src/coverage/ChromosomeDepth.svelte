<script lang="ts">
  import { message } from "../locale.ts";
  import { formatDepth, formatPercent, measuredChromosomes, type CoverageSummary } from "./model.ts";
  import "./tables.css";

  let { summary, compact = false }: { summary: CoverageSummary; compact?: boolean } = $props();
  const bars = $derived(measuredChromosomes(summary.chromosomes));
  const ceiling = $derived(Math.max(0, ...bars.map(({ depth }) => depth)));
  const hasBreadth = $derived(summary.chromosomes.some((row) => row.breadth_pct !== undefined));
  const sampledDepth = $derived(summary.depth_method === "sampled_windows");
  const sampledBreadth = $derived(summary.breadth_method === "sampled_windows");
</script>

{#if summary.chromosomes.length}
  {#if bars.length}
    <figure>
      <div class="depth-plot" aria-hidden="true">
        {#each bars as row (row.name)}
          <div class="depth-column" title={`${row.name}: ${formatDepth(row.depth, sampledDepth)}`}>
            <div class="track">
              <span style:height={`${ceiling ? (row.depth / ceiling) * 100 : 0}%`}></span>
            </div>
            <span class="chromosome">{row.name.replace(/^chr/i, "")}</span>
          </div>
        {/each}
      </div>
      <figcaption>{message("next.coverage.chartNote")}</figcaption>
    </figure>
  {/if}
  {#snippet table()}
    <div class="coverage-table">
      <table>
        <caption class="visually-hidden">{message("next.coverage.chromosomes")}</caption>
        <thead>
          <tr>
            <th scope="col">{message("next.coverage.chromosome")}</th>
            {#if bars.length}<th scope="col">{message("next.coverage.meanDepth")}</th>{/if}
            {#if hasBreadth}<th scope="col">{message("next.coverage.breadth")}</th>{/if}
          </tr>
        </thead>
        <tbody>
          {#each summary.chromosomes as row (row.name)}
            <tr>
              <th scope="row">{row.name}</th>
              {#if bars.length}
                <td>{formatDepth(row.depth, sampledDepth) ?? message("next.coverage.notMeasured")}</td>
              {/if}
              {#if hasBreadth}
                <td>
                  {row.breadth_pct === undefined
                    ? message("next.coverage.notMeasured")
                    : formatPercent(row.breadth_pct, sampledBreadth)}
                </td>
              {/if}
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/snippet}
  {#if compact}
    <details>
      <summary>{message("next.coverage.chromosomes")}</summary>
      {@render table()}
    </details>
  {:else}
    {@render table()}
  {/if}
{/if}

<style>
  figure {
    margin: 0;
  }
  .depth-plot {
    display: flex;
    gap: 2px;
    overflow: auto;
  }
  .depth-column {
    flex: 1 0 1.2rem;
    max-inline-size: 3rem;
    min-inline-size: 0;
    text-align: center;
  }
  .track {
    display: flex;
    align-items: flex-end;
    block-size: 3.6rem;
    border-block-end: 1px solid var(--c-border);
  }
  .track span {
    inline-size: 100%;
    border-radius: 3px 3px 0 0;
    background: var(--c-text-2);
  }
  .chromosome {
    display: block;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 11px;
    color: var(--c-text-2);
  }
  figcaption,
  summary {
    font-size: 13px;
    color: var(--c-text-2);
  }
  figcaption {
    margin-block-start: 4px;
  }
  details {
    margin-block-start: 7px;
  }
  summary {
    cursor: pointer;
  }
  .coverage-table {
    margin-block-start: 8px;
  }
</style>
