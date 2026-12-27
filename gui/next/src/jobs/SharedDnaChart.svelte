<script lang="ts">
  import Segmented from "../components/Segmented.svelte";
  import { formatNumber, message } from "../locale.ts";
  import { chromosomeLabel, type SharedChromosome, type SharedSegment } from "./shared-dna.ts";

  let { chromosomes }: { chromosomes: SharedChromosome[] } = $props();

  const minColumn = 17;
  const plotHeight = 360;
  const headHeight = 34;
  const rowHeight = 22;
  const labelWidth = 26;
  const totalWidth = 58;
  const barWidth = 10;

  type Layout = "vertical" | "horizontal";
  let layout = $state<Layout>("vertical");
  let width = $state(0);
  const fits = $derived(width >= chromosomes.length * minColumn);
  const vertical = $derived(layout === "vertical" && fits);
  const longest = $derived(Math.max(...chromosomes.map(({ length }) => length)));
  const column = $derived(Math.min(44, width / chromosomes.length));
  const chart = $derived(
    vertical
      ? { width: column * chromosomes.length, height: headHeight + plotHeight, scale: plotHeight / longest }
      : {
          width: Math.min(width, 900),
          height: chromosomes.length * rowHeight,
          scale: Math.max(1, Math.min(width, 900) - labelWidth - totalWidth) / longest,
        }
  );
  const someNotCompared = $derived(chromosomes.some(({ compared }) => !compared));

  const mb = (position: number) => formatNumber(position / 1e6, { maximumFractionDigits: 1 });
  const cm = (value: number, maximumFractionDigits = 1) => formatNumber(value, { maximumFractionDigits });
  const describe = (segment: SharedSegment) =>
    message("next.sharedDna.segmentLabel", {
      chromosome: chromosomeLabel(segment.chromosome),
      start: mb(segment.start - 1),
      end: mb(segment.end),
      cm: cm(segment.cm),
    });

  function bar(index: number, from: number, to: number, scale: number) {
    const start = from * scale;
    const size = Math.max(1.5, (to - from) * scale);
    return vertical
      ? { x: index * column + (column - barWidth) / 2, y: headHeight + start, width: barWidth, height: size }
      : { x: labelWidth + start, y: index * rowHeight + (rowHeight - barWidth) / 2, width: size, height: barWidth };
  }
</script>

<div class="chart-head">
  <h3 id="shared-dna-chart">{message("next.sharedDna.chart")}</h3>
  <Segmented
    label={message("next.sharedDna.layout")}
    options={[
      { value: "vertical", label: message("next.sharedDna.vertical") },
      { value: "horizontal", label: message("next.sharedDna.horizontal") },
    ]}
    value={layout}
    change={(value: Layout) => (layout = value)}
  />
</div>
<div class="sheet sheet-pad">
  <ul class="key" role="list">
    <li><span class="swatch shared"></span>{message("next.sharedDna.key.shared")}</li>
    <li><span class="swatch"></span>{message("next.sharedDna.key.notShared")}</li>
    {#if someNotCompared}
      <li><span class="swatch skipped"></span>{message("next.sharedDna.key.notCompared")}</li>
    {/if}
  </ul>
  <div class="plot" bind:clientWidth={width}>
    {#if width}
      <svg
        role="img"
        aria-label={message("next.sharedDna.chartLabel")}
        data-layout={vertical ? "vertical" : "horizontal"}
        width={chart.width}
        height={chart.height}
        viewBox={`0 0 ${chart.width} ${chart.height}`}
      >
        {#each chromosomes as chromosome, index (chromosome.name)}
          {@const label = chromosomeLabel(chromosome.name)}
          {@const sum = chromosome.cm ? cm(chromosome.cm, 0) : ""}
          {#if vertical}
            {@const middle = index * column + column / 2}
            <text class="total" x={middle} y="12" text-anchor="middle">{sum}</text>
            <text class="name" x={middle} y="27" text-anchor="middle">{label}</text>
          {:else}
            {@const base = index * rowHeight + rowHeight / 2 + 4}
            <text class="name" x={labelWidth - 8} y={base} text-anchor="end">{label}</text>
            <text class="total" x={chart.width} y={base} text-anchor="end">
              {sum && message("next.sharedDna.cm", { cm: sum })}
            </text>
          {/if}
          <rect
            class={["chromosome", !chromosome.compared && "skipped"]}
            rx="5"
            {...bar(index, 0, chromosome.length, chart.scale)}
          />
          {#each chromosome.segments as segment (segment.start)}
            <rect class="shared" rx="2" {...bar(index, segment.start - 1, segment.end, chart.scale)}>
              <title>{describe(segment)}</title>
            </rect>
          {/each}
        {/each}
      </svg>
    {/if}
  </div>
  <p class="note">
    {vertical ? message("next.sharedDna.totalsAbove") : message("next.sharedDna.totalsBeside")}
    {#if width && layout === "vertical" && !fits}{message("next.sharedDna.narrow")}{/if}
  </p>
  <details>
    <summary>{message("next.sharedDna.chartTable")}</summary>
    <table class="data-table" aria-label={message("next.sharedDna.chartLabel")}>
      <thead>
        <tr>
          <th scope="col">{message("next.sharedDna.chromosome")}</th>
          <th scope="col" class="num">{message("next.sharedDna.segments")}</th>
          <th scope="col" class="num">{message("next.sharedDna.cmColumn")}</th>
          <th scope="col" class="num">{message("next.sharedDna.mbColumn")}</th>
        </tr>
      </thead>
      <tbody>
        {#each chromosomes as chromosome (chromosome.name)}
          <tr>
            <th scope="row">{chromosomeLabel(chromosome.name)}</th>
            {#if chromosome.compared}
              <td class="num">{formatNumber(chromosome.segments.length)}</td>
              <td class="num">{cm(chromosome.cm)}</td>
              <td class="num">{cm(chromosome.mb)}</td>
            {:else}
              <td class="num" colspan="3">{message("next.sharedDna.key.notCompared")}</td>
            {/if}
          </tr>
        {/each}
      </tbody>
    </table>
  </details>
</div>

<style>
  .chart-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-2);
  }
  h3,
  .note {
    margin: 0;
  }
  h3 {
    font-size: inherit;
  }
  .key {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 16px;
    margin: 0 0 var(--sp-3);
    padding: 0;
    list-style: none;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  .key li {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .swatch {
    inline-size: 16px;
    block-size: 10px;
    border: 1px solid var(--c-border-strong);
    border-radius: 3px;
    background: var(--c-surface-3);
  }
  .swatch.shared {
    border-color: var(--c-primary);
    background: var(--c-primary);
  }
  .swatch.skipped {
    border-style: dashed;
    background: none;
  }
  .plot {
    min-inline-size: 0;
  }
  svg {
    display: block;
    max-inline-size: 100%;
  }
  .name,
  .total {
    font-size: 11px;
    font-variant-numeric: tabular-nums;
    fill: var(--c-text);
  }
  .total {
    font-size: 10px;
    fill: var(--c-text-2);
  }
  .chromosome {
    fill: var(--c-surface-3);
    stroke: var(--c-border-strong);
  }
  .chromosome.skipped {
    fill: none;
    stroke-dasharray: 3 3;
  }
  rect.shared {
    fill: var(--c-primary);
  }
  rect.shared:hover {
    fill: var(--c-text);
  }
  .note {
    margin-block: var(--sp-2);
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  summary {
    inline-size: fit-content;
    cursor: pointer;
  }
</style>
