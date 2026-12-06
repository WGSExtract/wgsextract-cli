<script lang="ts">
  import { ChevronUp } from "@lucide/svelte";
  import { message } from "../locale.ts";
  import { chromosomeDepthScale, formatDepth, formatPercent, type CoverageSummary } from "./model.ts";
  import "./tables.css";

  let { summary, compact = false }: { summary: CoverageSummary; compact?: boolean } = $props();
  const { nuclear, mitochondrial, ceiling } = $derived(chromosomeDepthScale(summary.chromosomes));
  const hasDepth = $derived(nuclear.length > 0 || mitochondrial.length > 0);
  const hasClipped = $derived(nuclear.some(({ clipped }) => clipped));
  const hasBreadth = $derived(summary.chromosomes.some((row) => row.breadth_pct !== undefined));
  const sampledDepth = $derived(summary.depth_method === "sampled_windows");
  const sampledBreadth = $derived(summary.breadth_method === "sampled_windows");
  const mean = $derived(summary.mean_depth);
  const meanLine = $derived(summary.scope === "whole_file" && mean && mean > 0 && mean < ceiling ? mean / ceiling : 0);

  function barLabel(name: string, depth: number, clipped: boolean) {
    const values = { chromosome: name, depth: formatDepth(depth, sampledDepth) ?? "" };
    return message(clipped ? "next.coverage.clippedBar" : "next.coverage.depthBar", values);
  }
</script>

{#if summary.chromosomes.length}
  {#if hasDepth}
    <figure>
      <div class="depth-panels">
        {#if nuclear.length}
          <div class="nuclear">
            <div class="plot-heading">
              <strong>{message("next.coverage.nuclear")}</strong>
              <span class="scale-limit">{formatDepth(ceiling)}</span>
            </div>
            <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide chromosome plots.) -->
            <div
              class="plot-scroll table-scroll"
              role="region"
              aria-label={message("next.coverage.nuclear")}
              tabindex="0"
            >
              <div class="depth-plot">
                {#if meanLine}
                  <div class="mean-line" style:--mean-fraction={meanLine}></div>
                {/if}
                {#each nuclear as row (row.name)}
                  {@const label = barLabel(row.name, row.depth, row.clipped)}
                  <div class="depth-column" role="img" aria-label={label} title={label}>
                    <div class="track">
                      <span class="depth-bar" style:height={`${row.fraction * 100}%`}></span>
                      {#if row.clipped}<ChevronUp class="clip-mark" size={14} aria-hidden="true" />{/if}
                    </div>
                    <span class="chromosome" aria-hidden="true">{row.name.replace(/^chr/i, "")}</span>
                  </div>
                {/each}
              </div>
            </div>
            {#if meanLine || hasClipped}
              <div class="plot-legend">
                {#if meanLine}<span>
                    <i class="mean-key" aria-hidden="true"></i>
                    {message("next.coverage.genomeMean", { depth: formatDepth(mean, sampledDepth) ?? "" })}
                  </span>{/if}
                {#if hasClipped}<span>
                    <ChevronUp size={14} aria-hidden="true" />
                    {message("next.coverage.clippedKey")}
                  </span>{/if}
              </div>
            {/if}
          </div>
        {/if}
        {#if mitochondrial.length}
          <dl class="mitochondrial">
            <dt>{message("next.coverage.mitochondrial")}</dt>
            {#each mitochondrial as row (row.name)}
              <dd>
                {#if mitochondrial.length > 1}<small>{row.name}:</small>{/if}
                {formatDepth(row.depth, sampledDepth)}
              </dd>
            {/each}
          </dl>
        {/if}
      </div>
      <figcaption>{message("next.coverage.chartNote")}</figcaption>
    </figure>
  {/if}
  {#snippet table()}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (The chromosome table can overflow at larger text sizes.) -->
    <div
      class="coverage-table table-scroll"
      role="region"
      aria-label={message("next.coverage.chromosomes")}
      tabindex="0"
    >
      <table>
        <caption class="visually-hidden">{message("next.coverage.chromosomes")}</caption>
        <thead>
          <tr>
            <th scope="col">{message("next.coverage.chromosome")}</th>
            {#if hasDepth}<th scope="col">{message("next.coverage.meanDepth")}</th>{/if}
            {#if hasBreadth}<th scope="col">{message("next.coverage.breadth")}</th>{/if}
          </tr>
        </thead>
        <tbody>
          {#each summary.chromosomes as row (row.name)}
            <tr>
              <th scope="row">{row.name}</th>
              {#if hasDepth}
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
    font-variant-numeric: tabular-nums;
  }
  .depth-panels {
    display: flex;
    flex-wrap: wrap;
    gap: 12px 20px;
  }
  .nuclear {
    flex: 1 1 28rem;
    min-width: 0;
  }
  .plot-heading {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 6px;
    font-size: 13px;
  }
  .scale-limit {
    color: var(--c-text-2);
  }
  .depth-plot {
    --track-height: 5rem;
    position: relative;
    display: flex;
    gap: 2px;
    min-inline-size: max-content;
    padding-block-start: 4px;
    background: linear-gradient(var(--c-border), var(--c-border)) no-repeat left 4px / 100% 1px;
  }
  .mean-line {
    position: absolute;
    z-index: 1;
    inset-inline: 0;
    inset-block-end: calc(20px + var(--track-height) * var(--mean-fraction));
    border-block-start: 1px dashed var(--c-primary);
    pointer-events: none;
  }
  .depth-column {
    flex: 1 0 1rem;
    max-inline-size: 3rem;
    inline-size: 1rem;
    text-align: center;
  }
  .track {
    position: relative;
    display: flex;
    align-items: flex-end;
    block-size: var(--track-height);
    border-block-end: 1px solid var(--c-border);
  }
  .depth-bar {
    inline-size: 100%;
    border-radius: 3px 3px 0 0;
    background: var(--c-text-3);
  }
  .track :global(.clip-mark) {
    position: absolute;
    inset: 2px auto auto 50%;
    translate: -50% 0;
    color: var(--c-surface);
  }
  .chromosome {
    display: block;
    line-height: 20px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 11px;
    color: var(--c-text-2);
  }
  .plot-legend,
  .plot-legend span {
    display: flex;
    align-items: center;
    gap: 5px;
  }
  .plot-legend {
    flex-wrap: wrap;
    gap: 4px 14px;
    margin-block-start: 4px;
    color: var(--c-text-2);
    font-size: 12px;
  }
  .mean-key {
    inline-size: 14px;
    border-block-start: 1px dashed var(--c-primary);
  }
  .mitochondrial {
    flex: 0 1 7.5rem;
    align-self: stretch;
    margin: 0;
    border-inline-start: 1px solid var(--c-border);
    padding-inline-start: 16px;
    font-size: 13px;
  }
  .mitochondrial dd {
    margin: 2px 0 0;
    color: var(--v2-mt);
    font-size: 18px;
    font-weight: 650;
  }
  @container main (max-width: 600px) {
    .depth-panels {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: var(--sp-3);
    }
    .mitochondrial {
      display: flex;
      flex-wrap: wrap;
      align-items: baseline;
      gap: var(--sp-1) var(--sp-3);
      border-inline-start: 0;
      border-block-start: 1px solid var(--c-border);
      padding: var(--sp-2) 0 0;
    }
    .mitochondrial dd {
      margin: 0;
    }
  }
  figcaption,
  summary {
    font-size: 13px;
    color: var(--c-text-2);
  }
  figcaption {
    margin-block-start: 8px;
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
