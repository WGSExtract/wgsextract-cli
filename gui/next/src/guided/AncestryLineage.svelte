<script lang="ts">
  import { ancestrySource, lineageOptions, reportedTree, reportedYMarkerCount, supportsLineage } from "./ancestry.ts";
  import { runKey, runResult, type AncestryRun } from "./ancestry-jobs.ts";
  import GuidedRun from "./GuidedRun.svelte";
  import { jobLink, type Parameters } from "./operations.ts";
  import { resultFor, type ResultLookup } from "./saved-results.svelte.ts";

  let { input, installed, lookup, params, runs }: {
    input: string; installed: boolean; lookup: ResultLookup;
    params?: Parameters; runs: Map<string, AncestryRun>;
  } = $props();
  const source = $derived(ancestrySource(input));
</script>

<section class="guided-section" aria-labelledby="guided-lineage">
  <h2 id="guided-lineage">Lineage</h2>
  {#if source === "kit"}
    <div class="sheet sheet-pad">
      <strong>No lineage from this kit</strong>
      <p class="guided-note">DNA-test files can estimate proportions here, but this guide needs a genome file for paternal or maternal haplogroups.</p>
    </div>
  {:else}
    <div class="sheet guided-lines">
      {#each lineageOptions as line (line.key)}
        {@const supported = supportsLineage(input, line.key)}
        {@const saved = supported ? resultFor(lookup, line.op) : undefined}
        {@const result = !supported ? undefined : installed ? saved?.result : runResult(runs.get(runKey(line.op, params)))}
        {@const haplogroup = result?.metrics?.haplogroup}
        {@const score = result?.metrics?.[line.score]}
        {@const marker = result?.metrics?.haplogroup_marker}
        {@const tree = reportedTree(result?.details)}
        {@const validMarkers = line.key === "y" ? reportedYMarkerCount(result?.details, haplogroup) : undefined}
        <div class="lineage" data-line={line.key}>
          <h3>{line.title} <small>{line.description}</small></h3>
          {#if typeof haplogroup === "string" && haplogroup}
            <p class="guided-haplogroup"><bdi>{haplogroup}</bdi></p>
            {#if result?.metrics?.synthetic_preview === true}<p>Synthetic preview result</p>{/if}
            {#if typeof score === "number" || (typeof score === "string" && score)}
              <p><strong>Quality score:</strong> {score}</p>
            {/if}
            {#if typeof marker === "string" && marker}<p><strong>Reported marker:</strong> <code>{marker}</code></p>{/if}
            {#if validMarkers !== undefined}<p>{validMarkers.toLocaleString()} valid markers reported by Yleaf</p>{/if}
            {#if tree}<p><strong>Tree:</strong> {tree}</p>{/if}
          {:else if !source}
            <p>Choose a source to see lineage results.</p>
          {:else if !supported}
            <p>Use a BAM, CRAM or VCF to find this haplogroup.</p>
          {:else if lookup.state === "ready"}
            <p>No saved lineage result matches this source.</p>
          {:else}
            <p>No lineage result loaded for this source.</p>
          {/if}
          {#if saved}
            <a href={jobLink(saved.id)}>View saved lineage result</a>
            <details class="lineage-run">
              <summary>Run again</summary>
              <GuidedRun op={line.op} {params} {runs} label="Run lineage again" />
            </details>
          {:else if supported}
            <GuidedRun op={line.op} {params} {runs} label={`Find ${line.key === "y" ? "Y-DNA" : "mtDNA"} haplogroup`} />
          {/if}
        </div>
      {/each}
    </div>
  {/if}
  <details class="guided-more">
    <summary>What’s a haplogroup?</summary>
    <p>A haplogroup is a branch of the human lineage tree defined by shared variants. It follows a single line of ancestors. Sharing a branch does not mean two people are closely related.</p>
  </details>
</section>
