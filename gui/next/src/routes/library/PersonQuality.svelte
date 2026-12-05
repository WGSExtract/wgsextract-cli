<script lang="ts">
  import ChromosomeDepth from "../../coverage/ChromosomeDepth.svelte";
  import CoverageFacts from "../../coverage/CoverageFacts.svelte";
  import { coverageState, measuredChromosomes } from "../../coverage/model.ts";
  import { jobHref, bytes } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import { buildReference, toolFileHref } from "./model.ts";

  let { file, person }: { file: GenomeFile; person: Person } = $props();
  const coverage = $derived(file.coverage);
  const evidence = $derived(file.sex_evidence);
  const hasSexDepths = $derived.by(() => {
    if (evidence?.value.toLowerCase() !== "male" || (!evidence.declared && evidence.confidence === "low")) return false;
    const names = measuredChromosomes(coverage?.chromosomes ?? []).map(({ name }) => name.replace(/^chr/i, ""));
    return names.includes("X") && names.includes("Y") && names.some((name) => /^\d+$/.test(name));
  });
</script>

<div class="quality">
  <div class="quality-actions">
    <span>{coverageState(file.depth, coverage?.sampled ?? file.depth_estimated)}</span>
    {#if file.status !== "being_made"}
      <a href={toolFileHref("coverage", person, [file])}>{message("next.coverage.detailAction")}</a>
    {/if}
    {#if coverage}
      <a href={jobHref(coverage.job_id)}>{message("next.coverage.openResult")}</a>
    {/if}
  </div>
  <CoverageFacts
    summary={coverage}
    depth={file.depth}
    estimated={file.depth_estimated}
    reference={buildReference(file) || text.referenceUnknown}
    size={bytes(file.size_gb * 1e9)}
    alignment
  />
  {#if coverage?.chromosomes.length}
    <ChromosomeDepth summary={coverage} compact />
    {#if hasSexDepths}<p>{message("next.coverage.maleChromosomes")}</p>{/if}
  {/if}
</div>

<style>
  .quality {
    display: grid;
    gap: 8px;
    margin-block-start: 10px;
    min-width: 0;
  }
  .quality-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .quality-actions span {
    font-weight: 650;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
