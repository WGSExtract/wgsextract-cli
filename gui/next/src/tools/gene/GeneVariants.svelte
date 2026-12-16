<script lang="ts">
  import { filteredVariants, geneFilters, type GeneDocument } from "../../../../app/shared/gene-page.js";
  import { variantLocus } from "../../../../app/shared/viewer-rows.js";
  import { display, percent, type Filter, type GeneText } from "./gene.ts";

  let {
    result,
    t,
    filter = $bindable("all"),
    onExport,
    onReveal,
    exportStatus,
    busy,
    onView,
  }: {
    result: GeneDocument;
    t: GeneText;
    filter?: Filter;
    onExport: () => void;
    onReveal?: () => void;
    exportStatus: string;
    busy: boolean;
    onView?: (locus: string, opener: HTMLButtonElement) => void;
  } = $props();
  const { gene, variants } = $derived(result);
  const shown = $derived(filteredVariants(variants.rows, filter));
  const columns = [
    ["consequence", "consequence"],
    ["impact", "impact"],
    ["hgvs", "hgvs"],
    ["zygosity", "zygosity"],
    ["depth", "depth"],
    ["clinvar", "clinvar_significance"],
    ["gnomad", "gnomad_af"],
    ["acmg", "acmg_class"],
    ["quality", "filter"],
  ] as const;
</script>

{#if variants.status === "ok"}
  <section class="gene-section" aria-labelledby="gene-variants">
    <h3 id="gene-variants">{t("variantsTitle", { gene: gene.symbol })}</h3>
    <div class="gene-actions">
      <div class="gene-filter">
        <label for="gene-filter">{t("filter")}</label>
        <select id="gene-filter" class="tool-input" bind:value={filter} disabled={busy}>
          {#each ["all", ...geneFilters] as choice (choice)}
            <option value={choice}>{t(`filter.${choice}`, { af: percent(variants.rareAF) })}</option>
          {/each}
        </select>
      </div>
      <button class="ui-button" type="button" onclick={onExport} disabled={busy}>{t("export")}</button>
      {#if onReveal}<button class="ui-button" type="button" onclick={onReveal}>{t("reveal")}</button>{/if}
    </div>
    {#if exportStatus}<p role="status">{exportStatus}</p>{/if}
    <p role="status">
      {t("variantsCount", { shown: shown.length, total: variants.total })}
      {#if variants.truncated}{t("truncated", { count: variants.rows.length })}{/if}
    </p>
    {#if variants.annotations.includes("acmg")}<p>{t("acmgNote")}</p>{/if}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (The table can overflow horizontally.) -->
    <div class="gene-scroll" role="region" aria-labelledby="gene-variants" tabindex="0">
      <table>
        <thead>
          <tr>
            <th scope="col">{t("col.position")}</th><th scope="col">{t("col.change")}</th>
            {#each columns as [label] (label)}<th scope="col" class:num={label === "depth" || label === "gnomad"}>
                {t(`col.${label}`)}
              </th>{/each}
          </tr>
        </thead>
        <tbody>
          {#each shown as { values: v }, index (index)}
            {@const locus = variantLocus(v.chrom, v.pos, v.ref)}
            <tr>
              <td dir="ltr">
                {#if locus && onView}
                  <button
                    type="button"
                    class="gene-locus"
                    aria-label={`${t("open")}: ${v.chrom}:${v.pos}`}
                    onclick={(event) => onView?.(locus, event.currentTarget)}
                  >
                    {v.chrom}:{v.pos}
                  </button>
                {:else}{locus ? `${v.chrom}:${v.pos}` : "—"}{/if}
              </td>
              <td dir="ltr">{v.ref && v.alt ? `${v.ref}>${v.alt}` : "—"}</td>
              {#each columns as [label, key] (key)}
                <td class:num={label === "depth" || label === "gnomad"}>
                  {display(label === "hgvs" ? [v.hgvs_p, v.hgvs_c].filter(Boolean).join(" ") : v[key])}
                </td>
              {/each}
            </tr>
          {:else}<tr><td colspan={columns.length + 2}>{t("noVariants")}</td></tr>{/each}
        </tbody>
      </table>
    </div>
    <details>
      <summary>{t("provenanceTitle")}</summary>
      <p>{t("provenanceFile", { file: display(variants.file) })}</p>
      <ul>
        {#each variants.provenance as { annotation, header } (annotation)}
          <li>
            <strong>{annotation}</strong>
            {#if header.length}
              <ul>
                {#each header as line, index (index)}<li><code dir="ltr">{line}</code></li>{/each}
              </ul>
            {:else}{t("provenanceUnknown")}{/if}
          </li>
        {:else}<li>{t("provenanceUnknown")}</li>{/each}
      </ul>
    </details>
  </section>
{/if}

<style>
  .gene-filter {
    display: grid;
    gap: 0.35rem;
    min-inline-size: 0;
  }
  details {
    margin-block-start: 1rem;
    overflow-wrap: anywhere;
  }
  .gene-locus {
    background: none;
    border: 0;
    padding: 0;
    color: var(--c-accent);
    font: inherit;
    text-decoration: underline;
    cursor: pointer;
  }
</style>
