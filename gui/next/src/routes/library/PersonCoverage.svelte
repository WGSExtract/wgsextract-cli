<script lang="ts">
  import ChromosomeDepth from "../../coverage/ChromosomeDepth.svelte";
  import CoverageFacts from "../../coverage/CoverageFacts.svelte";
  import { coverageState, measuredChromosomes } from "../../coverage/model.ts";
  import { jobHref, bytes } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import { buildReference, toolFileHref } from "./model.ts";

  let {
    files,
    file,
    person,
    select,
    heading = $bindable(),
  }: {
    files: GenomeFile[];
    file: GenomeFile;
    person: Person;
    select: (id: string) => void;
    heading?: HTMLHeadingElement;
  } = $props();
  const coverage = $derived(file.coverage);
  const status = $derived(
    coverage
      ? message(coverage.sampled ? "next.coverage.sampled" : "next.coverage.measured")
      : coverageState(file.depth, file.depth_estimated)
  );
  const evidence = $derived(file.sex_evidence);
  const hasSexDepths = $derived.by(() => {
    if (evidence?.value.toLowerCase() !== "male" || (!evidence.declared && evidence.confidence === "low")) return false;
    const names = measuredChromosomes(coverage?.chromosomes ?? []).map(({ name }) => name.replace(/^chr/i, ""));
    return names.includes("X") && names.includes("Y") && names.some((name) => /^\d+$/.test(name));
  });
</script>

<section class="person-section" id="person-coverage" aria-labelledby="person-coverage-heading">
  <div class="person-section-head">
    <h2 id="person-coverage-heading" tabindex="-1" bind:this={heading}>{message("next.coverage.section")}</h2>
  </div>
  <div class="sheet sheet-pad coverage">
    {#if files.length > 1}
      <label class="coverage-source">
        <span>{message("next.coverage.source")}</span>
        <select value={file.id} onchange={(event) => select(event.currentTarget.value)}>
          {#each files as source (source.id)}
            <option value={source.id}>{source.name}</option>
          {/each}
        </select>
      </label>
    {:else}
      <p class="coverage-file">{file.name}</p>
    {/if}
    <div class="coverage-actions">
      <span>{status}</span>
      <a
        class="ui-button"
        data-size="small"
        data-kind={coverage ? undefined : "primary"}
        href={toolFileHref("coverage", person, [file])}
      >
        {message("next.coverage.detailAction")}
      </a>
      {#if coverage}
        <a class="ui-button" data-kind="primary" data-size="small" href={jobHref(coverage.job_id)}>
          {message("next.coverage.openResult")}
        </a>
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
      {#key file.id}
        <ChromosomeDepth summary={coverage} compact />
      {/key}
      {#if hasSexDepths}<p>{message("next.coverage.maleChromosomes")}</p>{/if}
    {:else}
      <p>{message("next.coverage.measurePrompt")}</p>
    {/if}
  </div>
</section>

<style>
  .coverage {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-width: 0;
  }
  .coverage-source,
  .coverage-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .coverage-source select {
    min-width: 0;
    max-width: 100%;
  }
  .coverage-actions span,
  .coverage-file {
    font-weight: 650;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .coverage-file {
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
</style>
