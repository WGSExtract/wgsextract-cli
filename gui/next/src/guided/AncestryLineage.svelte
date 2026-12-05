<script lang="ts">
  import { ancestrySource, lineageOptions, reportedTree, reportedYMarkerCount, supportsLineage } from "./ancestry.ts";
  import { runKey, runResult, type AncestryRun } from "./ancestry-jobs.ts";
  import GuidedRun from "./GuidedRun.svelte";
  import { jobLink, type Parameters } from "./operations.ts";
  import type { ResultLookup } from "./saved-results.svelte.ts";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { historicYResultNotice, yResultForceNote } from "../sample-sex.ts";
  import { preferredLineage } from "../y-result.ts";
  import { text } from "../strings.ts";

  let {
    input,
    installed,
    lookup,
    params,
    runs,
    yBlocked,
    person,
    file,
  }: {
    input: string;
    installed: boolean;
    lookup: ResultLookup;
    params?: Parameters;
    runs: Map<string, AncestryRun>;
    yBlocked?: string;
    person?: Person;
    file?: GenomeFile;
  } = $props();
  const source = $derived(ancestrySource(input));
</script>

<section class="guided-section" aria-labelledby="guided-lineage">
  <h2 id="guided-lineage">Lineage</h2>
  {#if source === "kit"}
    <div class="sheet sheet-pad">
      <strong>No lineage from this kit</strong>
      <p class="guided-note">
        DNA-test files can estimate proportions here, but this guide needs a genome file for paternal or maternal
        haplogroups.
      </p>
    </div>
  {:else}
    <div class="sheet guided-lines">
      {#each lineageOptions as line (line.key)}
        {@const blocked = line.key === "y" ? yBlocked : undefined}
        {@const supported = supportsLineage(input, line.key)}
        {@const candidates =
          supported && lookup.state === "ready" ? lookup.jobs.filter(({ op }) => op === line.op) : []}
        {@const saved =
          preferredLineage(
            candidates.map((job) => ({ job, file })),
            person
          )?.job ?? candidates[0]}
        {@const result = !supported
          ? undefined
          : installed
            ? saved?.result
            : runResult(runs.get(runKey(line.op, params)))}
        {@const haplogroup = result?.metrics?.haplogroup}
        {@const historic = result && historicYResultNotice(saved ?? { op: line.op, result }, person, file)}
        {@const score = result?.metrics?.[line.score]}
        {@const marker = result?.metrics?.haplogroup_marker}
        {@const tree = reportedTree(result?.details)}
        {@const validMarkers = line.key === "y" ? reportedYMarkerCount(result?.details, haplogroup) : undefined}
        <div class="lineage" data-line={line.key}>
          <h3 id={line.key === "mt" ? "guided-maternal-line" : undefined} tabindex="-1">
            {line.title} <small>{line.description}</small>
          </h3>
          {#if historic}
            <p>{historic}</p>
          {:else if typeof haplogroup === "string" && haplogroup}
            {#if line.key === "y"}<YHaplogroup
                value={haplogroup}
                note={yResultForceNote(saved)}
                metrics={result?.metrics}
              />
            {:else}<p class="guided-haplogroup"><bdi>{haplogroup}</bdi></p>{/if}
            {#if result?.metrics?.synthetic_preview === true}<p>Synthetic preview result</p>{/if}
            {#if line.key === "mt" && (typeof score === "number" || (typeof score === "string" && score))}
              <p><strong>Quality score:</strong> {score}</p>
            {/if}
            {#if typeof marker === "string" && marker}<p>
                <strong>Reported marker:</strong> <code>{marker}</code>
              </p>{/if}
            {#if validMarkers !== undefined}<p>{text.yPanelMarkers(validMarkers.toLocaleString())}</p>{/if}
            {#if tree}<p><strong>Tree:</strong> {tree}</p>{/if}
          {:else if blocked}
            <p>Y-DNA analysis is unavailable.</p>
          {:else if !source}
            <p>Choose a source to see lineage results.</p>
          {:else if !supported}
            <p>Use a BAM, CRAM or VCF to find this haplogroup.</p>
          {:else if lookup.state === "ready"}
            <p>No saved lineage result matches this source.</p>
          {:else}
            <p>No lineage result loaded for this source.</p>
          {/if}
          {#if blocked}
            {#if !historic}<p>{blocked}</p>{/if}
            <button
              type="button"
              class="ui-button"
              data-size="small"
              onclick={() => document.getElementById("guided-maternal-line")?.focus()}
            >
              Use mtDNA instead
            </button>
          {/if}
          {#if saved}
            <a href={jobLink(saved.id)}>{historic ? "View anyway" : "View saved lineage result"}</a>
          {/if}
          {#if saved && !blocked}
            <details class="lineage-run">
              <summary>Run again</summary>
              <GuidedRun op={line.op} {params} {runs} label="Run lineage again" />
            </details>
          {:else if !saved && supported && !blocked}
            <GuidedRun op={line.op} {params} {runs} label={`Find ${line.key === "y" ? "Y-DNA" : "mtDNA"} haplogroup`} />
          {/if}
        </div>
      {/each}
    </div>
  {/if}
  <details class="guided-more">
    <summary>What’s a haplogroup?</summary>
    <p>
      A haplogroup is a branch of the human lineage tree defined by shared variants. It follows a single line of
      ancestors. Sharing a branch does not mean two people are closely related.
    </p>
  </details>
</section>
