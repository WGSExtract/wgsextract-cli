<script lang="ts">
  import { SvelteMap } from "svelte/reactivity";
  import { ChevronUp, Info } from "@lucide/svelte";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { message } from "../locale.ts";
  import { chromosomeDepthScale, formatDepth, formatPercent, type CoverageSummary } from "./model.ts";
  import "./tables.css";

  let {
    summary,
    compact = false,
    sexDepthNote,
    femaleYNote,
  }: {
    summary: CoverageSummary;
    compact?: boolean;
    sexDepthNote?: string;
    femaleYNote?: { text: string; linkLabel: string; href: string };
  } = $props();
  const instanceId = $props.id();
  const tooltipId = `${instanceId}-tooltip`;
  const descriptionId = `${instanceId}-description`;
  const { nuclear, mitochondrial, ceiling } = $derived(chromosomeDepthScale(summary.chromosomes));
  const hasDepth = $derived(nuclear.length > 0 || mitochondrial.length > 0);
  const hasClipped = $derived(nuclear.some(({ clipped }) => clipped));
  const hasBreadth = $derived(summary.chromosomes.some((row) => row.breadth_pct !== undefined));
  const sampledDepth = $derived(summary.depth_method === "sampled_windows");
  const sampledBreadth = $derived(summary.breadth_method === "sampled_windows");
  const mean = $derived(summary.mean_depth);
  const meanLine = $derived(summary.scope === "whole_file" && mean && mean > 0 && mean < ceiling ? mean / ceiling : 0);

  type ActiveMode = "hover" | "focus" | "pin";

  const HOVER_LEAVE_GRACE_MS = 150;

  let plotScroll = $state<HTMLDivElement>();
  let plotEl = $state<HTMLDivElement>();
  let tooltipShellEl = $state<HTMLDivElement>();
  let tooltipEl = $state<HTMLDivElement>();
  let activeBar = $state<string | null>(null);
  let activeMode = $state<ActiveMode | null>(null);
  let tooltipPlacement = $state<"below" | "above" | "left" | "right">("below");
  let hoveredBar: string | null = null;
  let tooltipHovered = false;
  let dismissedHoverBar: string | null = null;
  let clippedHoverBar: string | null = null;
  let suppressFocusBar: string | null = null;
  let leaveTimer: ReturnType<typeof setTimeout> | null = null;
  let pointerDownBar: string | null = null;
  let pointerDownType: string | null = null;

  const columnElements = new SvelteMap<string, HTMLButtonElement>();
  const activeRow = $derived(activeBar ? nuclear.find((row) => row.name === activeBar) : undefined);

  function isSexChromosome(name: string) {
    return /^(?:chr)?[xy]$/i.test(name);
  }

  function isYChromosome(name: string) {
    return /^(?:chr)?y$/i.test(name);
  }

  function barLabel(name: string, depth: number, clipped: boolean) {
    const values = { chromosome: name, depth: formatDepth(depth, sampledDepth) ?? "" };
    return message(clipped ? "next.coverage.clippedBar" : "next.coverage.depthBar", values);
  }

  function clearLeaveTimer() {
    if (leaveTimer !== null) {
      clearTimeout(leaveTimer);
      leaveTimer = null;
    }
  }

  function hideTooltip(dismissCurrentHover = false) {
    clearLeaveTimer();
    if (dismissCurrentHover && hoveredBar) {
      dismissedHoverBar = hoveredBar;
    }
    clippedHoverBar = null;
    tooltipHovered = false;
    activeBar = null;
    activeMode = null;
  }

  function scheduleHoverClose(barName: string) {
    clearLeaveTimer();
    leaveTimer = setTimeout(() => {
      leaveTimer = null;
      if (!tooltipHovered && hoveredBar !== barName && activeMode === "hover" && activeBar === barName) {
        activeBar = null;
        activeMode = null;
      }
    }, HOVER_LEAVE_GRACE_MS);
  }

  function registerColumn(node: HTMLButtonElement, name: string) {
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
    if (!activeRow || !tooltipEl || !tooltipShellEl) return;
    const anchor = columnElements.get(activeRow.name);
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const margin = 8;
    const gap = 8;
    const viewportWidth = document.documentElement.clientWidth;
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const visibleBottom = window.innerHeight - barHeight;
    const plotRect = plotScroll?.getBoundingClientRect();

    const intersectsViewport =
      rect.width > 0 &&
      rect.height > 0 &&
      rect.right > 0 &&
      rect.left < viewportWidth &&
      rect.bottom > 0 &&
      rect.top < visibleBottom;
    const intersectsPlot = plotRect
      ? rect.right > plotRect.left &&
        rect.left < plotRect.right &&
        rect.bottom > plotRect.top &&
        rect.top < plotRect.bottom
      : true;

    if (!intersectsViewport || !intersectsPlot) {
      const clippedHover = activeMode === "hover" ? hoveredBar : null;
      hideTooltip();
      clippedHoverBar = clippedHover;
      return;
    }

    const viewportMaxWidth = Math.max(0, viewportWidth - margin * 2);
    const plotAvailableWidth = plotRect
      ? Math.max(0, Math.min(plotRect.right, viewportWidth - margin) - Math.max(plotRect.left, margin))
      : viewportMaxWidth;
    const maxInline = plotAvailableWidth >= 140 ? Math.min(viewportMaxWidth, plotAvailableWidth) : viewportMaxWidth;
    const maxBlock = Math.max(0, visibleBottom - margin * 2);
    tooltipEl.style.maxInlineSize = `min(32ch, ${maxInline}px)`;
    tooltipEl.style.maxBlockSize = `${maxBlock}px`;

    const { offsetWidth, offsetHeight } = tooltipEl;
    const viewportMinLeft = margin;
    const viewportMaxLeft = Math.max(margin, viewportWidth - offsetWidth - margin);
    let minLeft = viewportMinLeft;
    let maxLeft = viewportMaxLeft;
    if (plotRect) {
      const plotMinLeft = Math.max(viewportMinLeft, plotRect.left);
      const plotMaxLeft = Math.min(viewportMaxLeft, plotRect.right - offsetWidth);
      if (plotMinLeft <= plotMaxLeft) {
        minLeft = plotMinLeft;
        maxLeft = plotMaxLeft;
      }
    }
    const idealLeft = rect.left + rect.width / 2 - offsetWidth / 2;
    let left = Math.max(minLeft, Math.min(idealLeft, maxLeft));

    const minTop = margin;
    const maxTop = Math.max(margin, visibleBottom - offsetHeight - margin);
    const graphBottom = plotRect ? Math.max(rect.bottom, plotRect.bottom) : rect.bottom;
    const belowTop = graphBottom + gap;
    const aboveTop = rect.top - offsetHeight - gap;
    let top: number;
    let placement: "below" | "above" | "left" | "right";
    let bridge: number;
    if (belowTop <= maxTop) {
      top = Math.max(minTop, belowTop);
      placement = "below";
      bridge = Math.max(gap, Math.ceil(top - rect.bottom)) + 2;
    } else if (aboveTop >= minTop) {
      top = Math.min(aboveTop, maxTop);
      placement = "above";
      bridge = Math.max(gap, Math.ceil(rect.top - (top + offsetHeight))) + 2;
    } else {
      const sideTop = Math.max(minTop, Math.min(rect.top + rect.height / 2 - offsetHeight / 2, maxTop));
      const leftSide = rect.left - offsetWidth - gap;
      const rightSide = rect.right + gap;
      if (leftSide >= viewportMinLeft) {
        left = Math.min(leftSide, viewportMaxLeft);
        top = sideTop;
        placement = "left";
        bridge = Math.max(gap, Math.ceil(rect.left - (left + offsetWidth))) + 2;
      } else if (rightSide <= viewportMaxLeft) {
        left = Math.max(viewportMinLeft, rightSide);
        top = sideTop;
        placement = "right";
        bridge = Math.max(gap, Math.ceil(left - rect.right)) + 2;
      } else {
        top = Math.max(minTop, Math.min(belowTop, maxTop));
        placement = "below";
        bridge = Math.max(gap, Math.ceil(top - rect.bottom)) + 2;
      }
    }

    tooltipPlacement = placement;
    tooltipShellEl.style.setProperty("--tooltip-bridge", `${bridge}px`);
    tooltipShellEl.style.left = `${left}px`;
    tooltipShellEl.style.top = `${top}px`;
  }

  function handlePointerEnter(name: string, event: PointerEvent) {
    if (event.pointerType === "touch") return;
    clippedHoverBar = null;
    clearLeaveTimer();
    hoveredBar = name;
    if (dismissedHoverBar === name) return;
    dismissedHoverBar = null;
    activeBar = name;
    activeMode = "hover";
  }

  function handlePointerMove(name: string, event: PointerEvent) {
    // WebKit can keep the same hover target across scrolling or resizing without a new pointerenter.
    if (clippedHoverBar === name && activeBar === null) handlePointerEnter(name, event);
  }

  function handlePointerLeave(name: string, event: PointerEvent) {
    if (event.pointerType === "touch") return;
    if (hoveredBar === name) hoveredBar = null;
    if (dismissedHoverBar === name) dismissedHoverBar = null;
    if (clippedHoverBar === name) clippedHoverBar = null;
    if (activeMode === "hover" && activeBar === name) {
      scheduleHoverClose(name);
    }
  }

  function handleTooltipPointerEnter(event: PointerEvent) {
    if (event.pointerType === "touch") return;
    clearLeaveTimer();
    tooltipHovered = true;
  }

  function handleTooltipPointerLeave(event: PointerEvent) {
    if (event.pointerType === "touch") return;
    tooltipHovered = false;
    if (activeMode === "hover" && activeBar) {
      scheduleHoverClose(activeBar);
    }
  }

  function handlePointerDown(name: string, event: PointerEvent) {
    pointerDownBar = name;
    pointerDownType = event.pointerType;
  }

  function handlePointerCancel(name: string) {
    if (pointerDownBar === name) {
      pointerDownBar = null;
      pointerDownType = null;
    }
  }

  function handleClick(name: string) {
    const viaPointer = pointerDownBar === name ? pointerDownType : null;
    pointerDownBar = null;
    pointerDownType = null;

    if (viaPointer === null) {
      // Keyboard activation (Enter or Space on native button): toggle focus tooltip.
      if (activeBar === name) {
        hideTooltip(true);
      } else {
        clearLeaveTimer();
        activeBar = name;
        activeMode = "focus";
      }
      return;
    }

    // Pointer click or touch tap: toggle pinned state; latest deliberate input wins over stale hover.
    if (activeBar === name && activeMode === "pin") {
      hideTooltip(true);
    } else {
      clearLeaveTimer();
      activeBar = name;
      activeMode = "pin";
      if (hoveredBar && hoveredBar !== name) {
        dismissedHoverBar = hoveredBar;
      }
    }
  }

  function handleFocus(name: string) {
    if (suppressFocusBar === name) {
      suppressFocusBar = null;
      return;
    }
    if (pointerDownBar === name) return;
    clearLeaveTimer();
    activeBar = name;
    activeMode = "focus";
  }

  function handleBlur(name: string, event: FocusEvent) {
    if (pointerDownBar === name) {
      pointerDownBar = null;
      pointerDownType = null;
    }
    const next = event.relatedTarget;
    if (next instanceof Node && tooltipEl?.contains(next)) {
      return;
    }
    if (activeBar === name && activeMode === "focus") {
      hideTooltip();
    }
  }

  function handleTooltipFocusIn() {
    clearLeaveTimer();
    if (activeBar && activeMode !== "pin") {
      activeMode = "focus";
    }
  }

  function handleTooltipFocusOut(event: FocusEvent) {
    const next = event.relatedTarget;
    if (next instanceof Node && tooltipEl?.contains(next)) {
      return;
    }
    if (activeBar && next instanceof Node && columnElements.get(activeBar)?.contains(next)) {
      return;
    }
    if (activeMode === "focus") {
      hideTooltip();
    }
  }

  function handleKeyDown() {
    pointerDownBar = null;
    pointerDownType = null;
  }

  $effect(() => {
    return () => {
      clearLeaveTimer();
    };
  });

  $effect(() => {
    if (!activeRow || !tooltipEl || !tooltipShellEl) return;
    positionTooltip();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        const currentBar = activeBar;
        const focusInTooltip = Boolean(
          tooltipEl && document.activeElement && tooltipEl.contains(document.activeElement)
        );
        hideTooltip(true);
        if (focusInTooltip && currentBar) {
          suppressFocusBar = currentBar;
          columnElements.get(currentBar)?.focus();
        }
      }
    }
    function onOutsidePointerDown(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Element && plotEl?.contains(target) && target.closest(".depth-column")) {
        return;
      }
      if (target instanceof Node && tooltipShellEl?.contains(target)) {
        return;
      }
      pointerDownBar = null;
      pointerDownType = null;
      hideTooltip();
    }
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onOutsidePointerDown, true);
    window.addEventListener("resize", positionTooltip);
    window.addEventListener("scroll", positionTooltip, true);
    return () => {
      clearLeaveTimer();
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onOutsidePointerDown, true);
      window.removeEventListener("resize", positionTooltip);
      window.removeEventListener("scroll", positionTooltip, true);
    };
  });
</script>

{#if summary.chromosomes.length}
  {#if hasDepth}
    <figure aria-describedby={descriptionId}>
      <div class="depth-panels">
        {#if nuclear.length}
          <div class="nuclear">
            <div class="plot-heading">
              <span class="chart-label">
                <strong>{message("next.coverage.nuclear")}</strong>
                {@render chartInfo()}
              </span>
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
                  <button
                    type="button"
                    class="depth-column"
                    aria-label={label}
                    aria-describedby={active ? tooltipId : undefined}
                    data-active={active ? "true" : undefined}
                    use:registerColumn={row.name}
                    onpointerenter={(event) => handlePointerEnter(row.name, event)}
                    onpointermove={(event) => handlePointerMove(row.name, event)}
                    onpointerleave={(event) => handlePointerLeave(row.name, event)}
                    onpointerdown={(event) => handlePointerDown(row.name, event)}
                    onpointercancel={() => handlePointerCancel(row.name)}
                    onclick={() => handleClick(row.name)}
                    onfocus={() => handleFocus(row.name)}
                    onblur={(event) => handleBlur(row.name, event)}
                    onkeydown={handleKeyDown}
                  >
                    <span class="track" aria-hidden="true">
                      <span class="depth-bar" style:height={`${row.fraction * 100}%`}></span>
                      {#if row.clipped}<ChevronUp class="clip-mark" size={16} aria-hidden="true" />{/if}
                    </span>
                    <span class="chromosome" aria-hidden="true">{row.name.replace(/^chr/i, "")}</span>
                  </button>
                  {#if active}
                    <div
                      class="bar-tooltip-shell"
                      role="tooltip"
                      id={tooltipId}
                      data-placement={tooltipPlacement}
                      bind:this={tooltipShellEl}
                      onpointerenter={handleTooltipPointerEnter}
                      onpointerleave={handleTooltipPointerLeave}
                    >
                      <div
                        class="bar-tooltip"
                        bind:this={tooltipEl}
                        onfocusin={handleTooltipFocusIn}
                        onfocusout={handleTooltipFocusOut}
                      >
                        <div class="bar-tooltip-title">{row.name}</div>
                        <dl class="bar-tooltip-metrics">
                          <div class="bar-tooltip-row">
                            <dt>{message("next.coverage.meanDepth")}</dt>
                            <dd>{formatDepth(row.depth, sampledDepth)}</dd>
                          </div>
                          {#if row.breadth_pct !== undefined}
                            <div class="bar-tooltip-row">
                              <dt>{message("next.coverage.breadth")}</dt>
                              <dd>{formatPercent(row.breadth_pct, sampledBreadth)}</dd>
                            </div>
                          {/if}
                        </dl>
                        {#if row.clipped}
                          <div class="bar-tooltip-note">
                            <ChevronUp size={16} aria-hidden="true" />
                            <span>{message("next.coverage.clippedKey")}</span>
                          </div>
                        {/if}
                        {#if sexDepthNote && isSexChromosome(row.name)}
                          <div class="bar-tooltip-note">
                            <span>{sexDepthNote}</span>
                          </div>
                        {/if}
                        {#if femaleYNote && isYChromosome(row.name) && row.depth > 0}
                          <div class="bar-tooltip-note bar-tooltip-note-stack">
                            <span>{femaleYNote.text}</span>
                            <a class="bar-tooltip-link" href={femaleYNote.href}>{femaleYNote.linkLabel}</a>
                          </div>
                        {/if}
                      </div>
                    </div>
                  {/if}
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
                    <ChevronUp size={16} aria-hidden="true" />
                    {message("next.coverage.clippedKey")}
                  </span>{/if}
              </div>
            {/if}
          </div>
        {/if}
        {#if mitochondrial.length}
          <dl class="mitochondrial">
            <dt class="chart-label">
              {message("next.coverage.mitochondrial")}
              {#if !nuclear.length}{@render chartInfo()}{/if}
            </dt>
            {#each mitochondrial as row (row.name)}
              <dd>
                {#if mitochondrial.length > 1}<small>{row.name}:</small>{/if}
                {formatDepth(row.depth, sampledDepth)}
              </dd>
            {/each}
          </dl>
        {/if}
      </div>
      <figcaption id={descriptionId} class="visually-hidden">{message("next.coverage.chartNote")}</figcaption>
    </figure>
  {/if}
  {#snippet chartInfo()}
    <span class="chart-info">
      <TermLink mode="tooltip" term="depth" definition={message("next.coverage.chartNote")}>
        <Info size={16} aria-hidden="true" />
        <span class="visually-hidden">{message("next.coverage.meanDepth")}</span>
      </TermLink>
    </span>
  {/snippet}
  {#snippet table()}
    {#if sexDepthNote}
      <p class="coverage-table-note">{sexDepthNote}</p>
    {/if}
    {#if femaleYNote}
      <p class="coverage-table-note">
        {femaleYNote.text}
        <a href={femaleYNote.href}>{femaleYNote.linkLabel}</a>
      </p>
    {/if}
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
  .chart-label {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .chart-info :global(button.term-link) {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-inline-size: var(--touch-target);
    min-block-size: var(--touch-target);
    vertical-align: middle;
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
    padding: 0;
    border: 0;
    background: transparent;
    color: inherit;
    font: inherit;
    text-align: center;
    cursor: pointer;
    border-radius: var(--r-xs);
    outline-offset: 1px;
    appearance: none;
  }
  @media (pointer: coarse) {
    .depth-column {
      flex: 1 0 var(--touch-target);
      min-inline-size: var(--touch-target);
      inline-size: var(--touch-target);
      max-inline-size: max(3rem, var(--touch-target));
    }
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
  .bar-tooltip-shell {
    position: fixed;
    z-index: 20;
    pointer-events: auto;
  }
  .bar-tooltip-shell::before {
    content: "";
    position: absolute;
    pointer-events: auto;
  }
  .bar-tooltip-shell[data-placement="below"]::before {
    inset-inline: 0;
    inset-block-end: 100%;
    block-size: var(--tooltip-bridge, 12px);
  }
  .bar-tooltip-shell[data-placement="above"]::before {
    inset-inline: 0;
    inset-block-start: 100%;
    block-size: var(--tooltip-bridge, 12px);
  }
  .bar-tooltip-shell[data-placement="right"]::before {
    inset-block: 0;
    inset-inline-end: 100%;
    inline-size: var(--tooltip-bridge, 12px);
  }
  .bar-tooltip-shell[data-placement="left"]::before {
    inset-block: 0;
    inset-inline-start: 100%;
    inline-size: var(--tooltip-bridge, 12px);
  }
  .bar-tooltip {
    inline-size: max-content;
    max-inline-size: min(32ch, calc(100vw - 16px));
    max-block-size: calc(100dvh - var(--dev-build-bar-height, 0px) - 16px);
    overflow-y: auto;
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
    pointer-events: auto;
  }
  .bar-tooltip-title {
    font-size: 13px;
    font-weight: 650;
    color: var(--c-text);
    margin-block-end: 3px;
    overflow-wrap: anywhere;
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
    min-inline-size: 0;
  }
  .bar-tooltip-row dt {
    color: var(--c-text-2);
    overflow-wrap: break-word;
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
    min-inline-size: 0;
    margin-block-start: 4px;
    padding-block-start: 4px;
    border-block-start: 1px solid var(--c-border);
    color: var(--c-text-2);
    overflow-wrap: break-word;
  }
  .bar-tooltip-note :global(svg) {
    flex-shrink: 0;
  }
  .bar-tooltip-note-stack {
    flex-direction: column;
    align-items: flex-start;
  }
  .bar-tooltip-link,
  .coverage-table-note a {
    color: var(--c-primary);
    text-decoration: underline;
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
  summary {
    font-size: 13px;
    color: var(--c-text-2);
  }
  details {
    margin-block-start: 7px;
  }
  summary {
    cursor: pointer;
  }
  .coverage-table-note {
    margin: 6px 0 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .coverage-table {
    margin-block-start: 8px;
  }
</style>
