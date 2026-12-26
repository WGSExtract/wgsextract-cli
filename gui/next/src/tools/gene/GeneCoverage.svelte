<script lang="ts">
  import type { GeneDocument } from "../../../../app/shared/gene-page.js";
  import { display, number, percent, transcriptExons, type GeneText } from "./gene.ts";

  let { result, t, selected = $bindable(0) }: { result: GeneDocument; t: GeneText; selected?: number } = $props();
  const transcript = $derived(result.transcripts.items[selected]);
  const exons = $derived(transcript ? transcriptExons(result, transcript) : []);
  const ordered = $derived([...exons].sort((a, b) => (a.number ?? 0) - (b.number ?? 0)));
  const start = $derived(Math.min(result.gene.start, transcript?.start ?? result.gene.start) - 1);
  const end = $derived(Math.max(result.gene.end, transcript?.end ?? result.gene.end));
  const x = (position: number) => ((position - start) * 1000) / Math.max(1, end - start);
  const { coverage } = $derived(result);
  const baseThreshold = $derived(number(coverage.threshold));
  const mixed = $derived(
    coverage.ploidy === "mixed" && coverage.haploidThreshold != null && coverage.haploidThreshold !== coverage.threshold
  );
  const haploidThreshold = $derived(
    mixed && coverage.haploidThreshold != null ? number(coverage.haploidThreshold) : ""
  );
  const threshold = $derived(mixed ? `${baseThreshold} / ${haploidThreshold}` : baseThreshold);
</script>

{#if transcript}
  <section class="gene-section" aria-labelledby="gene-transcripts">
    <h3 id="gene-transcripts">{t("transcriptsTitle")}</h3>
    <label>
      {t("transcript")}
      <select class="tool-input" bind:value={selected}>
        {#each result.transcripts.items as item, index (index)}
          <option value={index}>
            {t("transcriptOption", {
              accession: item.accession,
              coding: t(item.cdsStart == null ? "nonCoding" : "coding"),
              exons: item.exons.length,
              strand: item.strand,
            })}
          </option>
        {/each}
      </select>
    </label>
    <p>{t("transcriptSource", { source: display(result.transcripts.source) })}</p>
    <svg
      viewBox="0 0 1000 38"
      preserveAspectRatio="none"
      role="img"
      aria-label={t("diagram", { accession: transcript.accession })}
    >
      <line x1={x(transcript.start - 1)} x2={x(transcript.end)} y1="26" y2="26" class="axis" />
      {#each exons as exon (exon.key)}
        <rect
          x={Math.min(998, x(exon.start - 1))}
          y="16"
          width={Math.max(2, x(exon.end) - x(exon.start - 1))}
          height="20"
          class:below={exon.stats?.below}
          class:callable={exon.stats && !exon.stats.below}
          class:unknown={!exon.stats}
        >
          <title>
            {t("col.exon")}
            {exon.number} · {t(!exon.stats ? "legendUnknown" : exon.stats.below ? "below" : "callable")}
          </title>
        </rect>
      {/each}
      {#each result.variants.rows as { values }, index (index)}
        {#if typeof values.pos === "number"}
          <line x1={x(values.pos)} x2={x(values.pos)} y1="1" y2="13" class="variant" />
        {/if}
      {/each}
    </svg>
    <ul class="legend">
      {#each ["legendCallable", "legendBelow", "legendUnknown", "legendVariant"] as key (key)}
        <li><span class={key.slice("legend".length).toLowerCase()}></span>{t(key)}</li>
      {/each}
    </ul>
  </section>
{/if}
{#if ordered.length || coverage.gene}
  <section class="gene-section" aria-labelledby="gene-coverage">
    <h3 id="gene-coverage">{t("coverageTitle")}</h3>
    {#if coverage.status === "ok" && coverage.gene}<p>
        {#if mixed}
          {t("coverageSummaryMixed", {
            mean: number(coverage.gene.mean),
            fraction: percent(coverage.gene.callableFraction),
            threshold: baseThreshold,
            haploidThreshold,
          })}
        {:else}
          {t(coverage.ploidy === "haploid" ? "coverageSummaryHaploid" : "coverageSummary", {
            mean: number(coverage.gene.mean),
            fraction: percent(coverage.gene.callableFraction),
            threshold: baseThreshold,
          })}
        {/if}
      </p>{/if}
    {#if ordered.length}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (The table can overflow horizontally.) -->
      <div class="gene-scroll" role="region" aria-labelledby="gene-coverage" tabindex="0">
        <table>
          <thead>
            <tr>
              {#each ["exon", "position", "meanDepth", "lowestDepth", "callable", "status"] as column (column)}
                <th scope="col" class:num={column === "meanDepth" || column === "lowestDepth" || column === "callable"}>
                  {t(`col.${column}`, { threshold })}
                </th>
              {/each}
            </tr>
          </thead>
          <tbody>
            {#each ordered as { number: exon, start, end, stats, key } (key)}
              <tr>
                <th scope="row">{exon}</th><td dir="ltr">{result.gene.chrom}:{number(start)}–{number(end)}</td>
                <td class="num">{stats ? number(stats.mean) : "—"}</td>
                <td class="num">{stats ? number(stats.min) : "—"}</td>
                <td class="num">{stats ? percent(stats.callableFraction) : "—"}</td>
                <td>{t(!stats ? "legendUnknown" : stats.below ? "below" : "callable")}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </section>
{/if}

<style>
  svg {
    width: 100%;
    height: 44px;
    display: block;
  }
  .axis {
    stroke: var(--c-text-3);
    stroke-width: 1.5;
  }
  .callable {
    color: var(--c-success);
    fill: currentColor;
  }
  .below {
    color: var(--c-danger);
    fill: currentColor;
  }
  .unknown {
    color: var(--c-text-3);
    fill: currentColor;
  }
  .variant {
    color: var(--c-accent);
    stroke: currentColor;
    stroke-width: 2;
  }
  .legend {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem 1rem;
    padding: 0;
    list-style: none;
  }
  .legend span {
    display: inline-block;
    inline-size: 0.6rem;
    block-size: 0.6rem;
    background: currentColor;
    margin-inline-end: 0.35rem;
  }
</style>
