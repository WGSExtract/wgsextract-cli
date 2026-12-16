<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { formatDepth, formatPercent, type CoverageSummary } from "./model.ts";

  let {
    summary,
    depth,
    estimated = false,
    reference,
    size,
    alignment = false,
  }: {
    summary?: CoverageSummary;
    depth?: number | null;
    estimated?: boolean;
    reference?: string;
    size?: string;
    alignment?: boolean;
  } = $props();
  const mean = $derived(
    summary?.mean_depth === undefined
      ? formatDepth(depth, estimated)
      : formatDepth(summary.mean_depth, summary.depth_method === "sampled_windows")
  );
  const mapped = $derived(summary?.mapped_pct === undefined ? undefined : formatPercent(summary.mapped_pct));
  const reads = $derived(
    summary?.read_length === undefined
      ? undefined
      : message(
          summary.paired === true
            ? "next.coverage.readsPaired"
            : summary.paired === false
              ? "next.coverage.readsSingle"
              : "next.coverage.readsUnknown",
          { length: formatNumber(summary.read_length, { maximumFractionDigits: 1 }) }
        )
  );
  const facts = $derived([
    [message("next.coverage.meanDepth"), mean, "depth", "tooltip"],
    [message("next.coverage.mapped"), mapped, "mapped", "tooltip"],
    [message("next.coverage.reads"), reads, "reads", "tooltip"],
    [message("next.coverage.reference"), reference, "reference", "link"],
    [message("next.coverage.size"), size],
  ] as const);
</script>

{#if alignment || mean || mapped || reads}
  <dl class="coverage-facts">
    {#each facts as [label, value, term, mode] (label)}
      {#if value || alignment}
        <div>
          <dt>
            {#if term}<TermLink {term} {mode}>{label}</TermLink>{:else}{label}{/if}
          </dt>
          <dd>{value ?? message("next.coverage.notMeasured")}</dd>
        </div>
      {/if}
    {/each}
  </dl>
{/if}

<style>
  .coverage-facts {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 12px;
    margin: 0;
  }
  .coverage-facts > div {
    flex: 1 1 max-content;
    min-inline-size: 0;
    max-inline-size: 100%;
  }
  dt {
    color: var(--c-text-2);
    font-size: 12px;
  }
  dd {
    margin: 2px 0 0;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
  }
</style>
