<script lang="ts">
  import type { Job } from "../jobs/api.ts";
  import { formatNumber, message } from "../locale.ts";
  import { resultFacts, scoreRows } from "./result-readers.ts";
  import { ancestryRows, reportedPopulations, reportedTree } from "../guided/ancestry.ts";
  import { yResultForceNote } from "../sample-sex.ts";
  import LineageExternalLinks from "../components/LineageExternalLinks.svelte";
  import ResultEvidenceTable from "./ResultEvidenceTable.svelte";

  let { job }: { job: Job } = $props();
  const facts = $derived(resultFacts(job.op, job.result?.metrics));
  const scores = $derived(job.op === "health/pgs" ? scoreRows(job.result?.details) : []);
  const ancestry = $derived(job.op === "ancestry/admixture" ? ancestryRows(job.result?.metrics ?? {}, 7) : []);
  const tree = $derived(job.op.startsWith("lineage/") ? reportedTree(job.result?.details) : "");
  const forced = $derived(yResultForceNote(job));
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
    ancestry_build: "next.recipe.fact.reference_build",
    ancestry_confidence: "next.recipe.fact.confidence",
    ancestry_sites: "next.recipe.fact.sites",
    called: "next.recipe.fact.called",
    changed_files: "next.recipe.fact.changedFiles",
    files: "next.recipe.fact.files",
    flagged_pairs: "next.recipe.fact.flaggedPairs",
    freemix: "next.recipe.fact.contamination",
    freemix_confidence: "next.recipe.fact.confidence",
    freemix_sites: "next.recipe.fact.sites",
    haplogroup: "next.recipe.fact.haplogroup",
    haplogroup_marker: "next.recipe.marker",
    haplogroup_quality: "next.recipe.fact.quality",
    indels: "next.recipe.fact.indels",
    manifests: "next.recipe.fact.manifests",
    markers: "next.recipe.fact.markers",
    missing_files: "next.recipe.fact.missingFiles",
    modules_fail: "next.recipe.fact.failedModules",
    modules_pass: "next.recipe.fact.passedModules",
    modules_warn: "next.recipe.fact.warningModules",
    mt_contamination: "next.recipe.fact.contaminationStatus",
    pairs: "next.recipe.fact.pairs",
    panel: "next.recipe.fact.panel",
    qc_score: "next.recipe.fact.quality",
    q30_rate_after_filtering: "next.recipe.fact.q30",
    reads_after_filtering: "next.recipe.fact.readsAfter",
    reads_before_filtering: "next.recipe.fact.readsBefore",
    removed_indexes: "next.recipe.fact.removedIndexes",
    samples: "next.recipe.fact.samples",
    snps: "next.recipe.fact.snps",
    total_sequences: "next.recipe.fact.sequences",
  };
</script>

{#snippet fields(entries: typeof facts)}
  <dl class="sheet sheet-pad outcome">
    {#each entries as { key, value, type } (key)}
      <div>
        <dt>
          {message(key === "records" && job.op === "qc/vcf" ? "next.recipe.fact.variants" : (labels[key] ?? key))}
        </dt>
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

{#if facts.length || scores.length || ancestry.length}
  <section aria-label={message("next.recipe.outcome")}>
    <h4>{message("next.recipe.outcome")}</h4>
    {#if facts.length}{@render fields(facts)}{/if}
    {#each scores as row, index (index)}{@render fields(row)}{/each}
    {#if tree}<p>{message("next.recipe.reportedTree", { tree })}</p>{/if}
    {#if forced}<p class="notice">{forced}</p>{/if}
    <LineageExternalLinks op={job.op} metrics={job.result?.metrics} details={job.result?.details} />
    {#if ancestry.length}
      <ul aria-label={message("next.recipe.ancestryEvidence")}>
        {#each ancestry as { key, label, share, interval } (key)}
          {@const populations = reportedPopulations(job.result?.details, key)}
          <li>
            {label}: {formatNumber(share, { style: "percent", maximumFractionDigits: 1 })}
            {#if interval.length}({interval
                .map((value) => formatNumber(value, { style: "percent", maximumFractionDigits: 1 }))
                .join("–")}){/if}
            {#if populations.length}<small>{populations.join(", ")}</small>{/if}
          </li>
        {/each}
      </ul>
    {/if}
  </section>
{/if}
<ResultEvidenceTable op={job.op} details={job.result?.details} />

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
