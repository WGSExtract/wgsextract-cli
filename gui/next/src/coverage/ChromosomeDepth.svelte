<script lang="ts">
  import { SvelteMap } from "svelte/reactivity";
  import { ChevronUp } from "@lucide/svelte";
  import { message } from "../locale.ts";
  import { chromosomeDepthScale, formatDepth, formatPercent, type CoverageSummary } from "./model.ts";
  import "./tables.css";

  let { summary, compact = false }: { summary: CoverageSummary; compact?: boolean } = $props();
  const instanceId = $props.id();
  const tooltipId = `${instanceId}-tooltip`;
  const { nuclear, mitochondrial, ceiling } = $derived(chromosomeDepthScale(summary.chromosomes));
  const hasDepth = $derived(nuclear.length > 0 || mitochondrial.length > 0);
  const hasClipped = $derived(nuclear.some(({ clipped }) => clipped));
  const hasBreadth = $derived(summary.chromosomes.some((row) => row.breadth_pct !== undefined));
  const sampledDepth = $derived(summary.depth_method === "sampled_windows");
  const sampledBreadth = $derived(summary.breadth_method === "sampled_windows");
  const mean = $derived(summary.mean_depth);
  const meanLine = $derived(summary.scope === "whole_file" && mean && mean > 0 && mean < ceiling ? mean / ceiling : 0);

  let plotScroll = $state<HTMLDivElement>();
  let plotEl = $state<HTMLDivElement>();
  let tooltipEl = $state<HTMLDivElement>();
  let hovered = $state<string | null>(null);
  let focused = $state<string | null>(null);
  let pinned = $state<string | null>(null);
  let dismissed = $state(false);
  let touchTapTarget: string | null = null;

  const columnElements = new SvelteMap<string, HTMLDivElement>();
  const activeName = $derived(dismissed ? null : (hovered ?? pinned ?? focused));
  const activeRow = $derived(activeName ? nuclear.find((row) => row.name === activeName) : undefined);

  function barLabel(name: string, depth: number, clipped: boolean) {
    const values = { chromosome: name, depth: formatDepth(depth, sampledDepth) ?? "" };
    return message(clipped ? "next.coverage.clippedBar" : "next.coverage.depthBar", values);
  }

  function registerColumn(node: HTMLDivElement, name: string) {
    let current = name;
    columnElements.set(current, node);
    return {
      update(next: string) {
        if (next !== current) {
          if (columnElements.get(current) === node) columnElements.delete(current);
          current = next;
          columnElements.set(current, node);
        }
      },
      destroy() {
        if (columnElements.get(current) === node) columnElements.delete(current);
      },
    };
  }

  function positionTooltip() {
    if (!activeRow || !tooltipEl) return;
    const anchor = columnElements.get(activeRow.name);
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const { offsetWidth, offsetHeight } = tooltipEl;
    const margin = 8;
    const gap = 8;
    const viewportWidth = document.documentElement.clientWidth;
    const barHeight =
      Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0;

    const viewportMinLeft = margin;
    const viewportMaxLeft = Math.max(margin, viewportWidth - offsetWidth - margin);
    let minLeft = viewportMinLeft;
    let maxLeft = viewportMaxLeft;
    if (plotScroll) {
      const plotRect = plotScroll.getBoundingClientRect();
      const plotMinLeft = Math.max(viewportMinLeft, plotRect.left);
      const plotMaxLeft = Math.min(viewportMaxLeft, plotRect.right - offsetWidth);
      if (plotMinLeft <= plotMaxLeft) {
        minLeft = plotMinLeft;
        maxLeft = plotMaxLeft;
      }
    }
    const idealLeft = rect.left + rect.width / 2 - offsetWidth / 2;
    const left = Math.max(minLeft, Math.min(idealLeft, maxLeft));

    const minTop = margin;
    const maxTop = Math.max(margin, window.innerHeight - barHeight - offsetHeight - margin);
    const aboveTop = rect.top - offsetHeight - gap;
    const top = aboveTop >= minTop ? Math.min(aboveTop, maxTop) : Math.max(minTop, Math.min(rect.bottom + gap, maxTop));

    tooltipEl.style.left = `${left}px`;
    tooltipEl.style.top = `${top}px`;
  }

  function handlePointerEnter(name: string, event: PointerEvent) {
    if (event.pointerType === "touch") return;
    touchTapTarget = null;
    hovered = name;
    pinned = null;
    dismissed = false;
  }

  function handlePointerLeave(name: string, event: PointerEvent) {
    if (event.pointerType === "touch") return;
    if (hovered === name) hovered = null;
  }

  function handlePointerDown(name: string, event: PointerEvent) {
    if (event.pointerType === "touch") {
      touchTapTarget = name;
    } else {
      touchTapTarget = null;
    }
  }

  function handlePointerCancel(name: string) {
    if (touchTapTarget === name) touchTapTarget = null;
  }

  function handleClick(name: string) {
    if (touchTapTarget !== name) return;
    touchTapTarget = null;
    if (pinned === name) {
      pinned = null;
      focused = null;
    } else {
      pinned = name;
      dismissed = false;
    }
  }

  function handleFocus(name: string) {
    if (touchTapTarget === name) return;
    focused = name;
    dismissed = false;
  }

  function handleBlur(name: string) {
    if (focused === name) focused = null;
    if (touchTapTarget === name) touchTapTarget = null;
  }

  function handleKeyDown(name: string, event: KeyboardEvent) {
    touchTapTarget = null;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      if (activeName === name) {
        dismissed = true;
        pinned = null;
      } else {
        focused = name;
        dismissed = false;
      }
    }
  }

  $effect(() => {
    if (!activeRow || !tooltipEl) return;
    positionTooltip();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        dismissed = true;
        pinned = null;
      }
    }
    function onOutsidePointerDown(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Element && plotEl?.contains(target) && target.closest(".depth-column")) {
        return;
      }
      if (target instanceof Node && tooltipEl?.contains(target)) {
        return;
      }
      pinned = null;
      hovered = null;
      focused = null;
      touchTapTarget = null;
    }
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onOutsidePointerDown, true);
    window.addEventListener("resize", positionTooltip);
    window.addEventListener("scroll", positionTooltip, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onOutsidePointerDown, true);
      window.removeEventListener("resize", positionTooltip);
      window.removeEventListener("scroll", positionTooltip, true);
    };
  });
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
              bind:this={plotScroll}
            >
              <div class="depth-plot" bind:this={plotEl}>
                {#if meanLine}
                  <div class="mean-line" style:--mean-fraction={meanLine}></div>
                {/if}
                {#each nuclear as row (row.name)}
                  {@const label = barLabel(row.name, row.depth, row.clipped)}
                  {@const active = activeRow?.name === row.name}
                  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions (Each chromosome bar exposes keyboard, pointer, and touch value tooltips while keeping role="img".) -->
                  <div
                    class="depth-column"
                    role="img"
                    aria-label={label}
                    aria-describedby={active ? tooltipId : undefined}
                    data-active={active ? "true" : undefined}
                    tabindex="0"
                    use:registerColumn={row.name}
                    onpointerenter={(event) => handlePointerEnter(row.name, event)}
                    onpointerleave={(event) => handlePointerLeave(row.name, event)}
                    onpointerdown={(event) => handlePointerDown(row.name, event)}
                    onpointercancel={() => handlePointerCancel(row.name)}
                    onclick={() => handleClick(row.name)}
                    onfocus={() => handleFocus(row.name)}
                    onblur={() => handleBlur(row.name)}
                    onkeydown={(event) => handleKeyDown(row.name, event)}
                  >
                    <div class="track">
                      <span class="depth-bar" style:height={`${row.fraction * 100}%`}></span>
                      {#if row.clipped}<ChevronUp class="clip-mark" size={16} aria-hidden="true" />{/if}
                    </div>
                    <span class="chromosome" aria-hidden="true">{row.name.replace(/^chr/i, "")}</span>
                  </div>
                {/each}
              </div>
            </div>
            {#if activeRow}
              <div class="bar-tooltip" role="tooltip" id={tooltipId} bind:this={tooltipEl}>
                <div class="bar-tooltip-title">{activeRow.name}</div>
                <dl class="bar-tooltip-metrics">
                  <div class="bar-tooltip-row">
                    <dt>{message("next.coverage.meanDepth")}</dt>
                    <dd>{formatDepth(activeRow.depth, sampledDepth)}</dd>
                  </div>
                  {#if activeRow.breadth_pct !== undefined}
                    <div class="bar-tooltip-row">
                      <dt>{message("next.coverage.breadth")}</dt>
                      <dd>{formatPercent(activeRow.breadth_pct, sampledBreadth)}</dd>
                    </div>
                  {/if}
                </dl>
                {#if activeRow.clipped}
                  <div class="bar-tooltip-note">
                    <ChevronUp size={16} aria-hidden="true" />
                    <span>{message("next.coverage.clippedKey")}</span>
                  </div>
                {/if}
              </div>
            {/if}
            {#if meanLine || hasClipped}
              <div class="plot-legend">
                {#if meanLine}<span>
                    <i class="mean-key" aria-hidden="true"></i>
                    {message("next.coverage.genomeMean", { depth: formatDepth(mean, sampledDepth) ?? "" })}
                  </span>{/if}
                {#if hasClipped}<span>
                    <ChevronUp size={16} aria-hidden="true" />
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
    cursor: pointer;
    border-radius: var(--r-xs);
    outline-offset: 1px;
  }
  .depth-column[data-active="true"] {
    background: var(--c-primary-soft);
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
  .depth-column[data-active="true"] .depth-bar {
    background: var(--c-primary);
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
  .depth-column[data-active="true"] .chromosome {
    color: var(--c-text);
    font-weight: 600;
  }
  .bar-tooltip {
    position: fixed;
    z-index: 20;
    width: max-content;
    max-width: min(32ch, calc(100vw - 16px));
    box-sizing: border-box;
    padding: 6px 10px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    font-size: 12px;
    font-variant-numeric: tabular-nums;
    line-height: 1.35;
    pointer-events: none;
  }
  .bar-tooltip-title {
    font-size: 13px;
    font-weight: 650;
    color: var(--c-text);
    margin-block-end: 3px;
  }
  .bar-tooltip-metrics {
    margin: 0;
    display: grid;
    gap: 2px;
  }
  .bar-tooltip-row {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
  }
  .bar-tooltip-row dt {
    color: var(--c-text-2);
  }
  .bar-tooltip-row dd {
    margin: 0;
    font-weight: 600;
    color: var(--c-text);
    white-space: nowrap;
  }
  .bar-tooltip-note {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-block-start: 4px;
    padding-block-start: 4px;
    border-block-start: 1px solid var(--c-border);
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
