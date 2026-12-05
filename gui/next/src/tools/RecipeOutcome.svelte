<script lang="ts">
  import type { Job } from "../jobs/api.ts";
  import { formatNumber, message } from "../locale.ts";
  import { resultFacts, scoreRows } from "./result-readers.ts";

  let { job }: { job: Job } = $props();
  const facts = $derived(resultFacts(job.op, job.result?.metrics));
  const scores = $derived(job.op === "score/pgs" ? scoreRows(job.result?.details) : []);
  const labels: Record<string, string> = {
    aligner: "next.recipe.fact.aligner",
    annotations_applied: "next.recipe.fact.annotations_applied",
    annotations_failed: "next.recipe.fact.annotations_failed",
    annotations_skipped: "next.recipe.fact.annotations_skipped",
    comphet_variants: "next.recipe.fact.comphet_variants",
    denovo_variants: "next.recipe.fact.denovo_variants",
    engine: "next.recipe.fact.engine",
    failed: "next.recipe.fact.failed",
    findings: "next.recipe.fact.findings",
    inputs: "next.recipe.fact.inputs",
    mapped_records: "next.recipe.fact.mapped_records",
    match_rate: "next.recipe.fact.match_rate",
    percentile: "next.recipe.fact.percentile",
    pgs_id: "next.recipe.fact.pgs_id",
    recessive_variants: "next.recipe.fact.recessive_variants",
    records: "next.recipe.fact.records",
    reference_build: "next.recipe.fact.reference_build",
    rows: "next.recipe.fact.rows",
    sample: "next.recipe.fact.sample",
    score_sum: "next.recipe.fact.score_sum",
    skipped: "next.recipe.fact.skipped",
    succeeded: "next.recipe.fact.succeeded",
    types: "next.recipe.fact.types",
    unmapped_records: "next.recipe.fact.unmapped_records",
    variants: "next.recipe.fact.variants",
    variants_matched: "next.recipe.fact.variants_matched",
    variants_total: "next.recipe.fact.variants_total",
    vcf_sample: "next.recipe.fact.vcf_sample",
  };
</script>

{#snippet fields(entries: typeof facts)}
  <dl class="sheet sheet-pad outcome">
    {#each entries as { key, value, type } (key)}
      <div>
        <dt>{message(labels[key] ?? key)}</dt>
        <dd>
          {typeof value === "number"
            ? formatNumber(
                value,
                type === "fraction" ? { style: "percent", maximumFractionDigits: 2 } : { maximumSignificantDigits: 12 }
              )
            : value}
        </dd>
      </div>
    {/each}
  </dl>
{/snippet}

{#if facts.length || scores.length}
  <section aria-label={message("next.recipe.outcome")}>
    <h4>{message("next.recipe.outcome")}</h4>
    {#if facts.length}{@render fields(facts)}{/if}
    {#each scores as row, index (index)}{@render fields(row)}{/each}
  </section>
{/if}

<style>
  h4 {
    margin-block: var(--sp-3) var(--sp-2);
  }
  .outcome {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(115px, 100%), 1fr));
    gap: 8px 14px;
    margin: 4px 0;
    overflow-wrap: anywhere;
  }
  dt {
    color: var(--c-text-2);
    font-size: 12px;
  }
  dd {
    margin: 0;
    font-variant-numeric: tabular-nums;
    font-weight: 650;
  }
</style>
