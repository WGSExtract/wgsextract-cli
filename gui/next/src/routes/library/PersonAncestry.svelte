<script lang="ts">
  import { ancestryRows, lineageOptions, percent, supportsLineage } from "../../guided/ancestry.ts";
  import AncestryBar from "../../guided/AncestryBar.svelte";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { guidedFileHref } from "./model.ts";

  let { person, sources, results, loading, unavailable, retry }: {
    person: Person; sources: GenomeFile[];
    results: { file: GenomeFile; job: SavedResult }[];
    loading: boolean; unavailable: boolean; retry: () => void;
  } = $props();
  const proportions = $derived(results.find(({ job }) => job.op === "qc/ancestry"));
  const rows = $derived(ancestryRows(proportions?.job.result?.metrics ?? {}, 7));
  const lineageSource = $derived(sources.find((file) => file.path && supportsLineage(file.path, "y")));
  const proportionsHref = $derived(guidedFileHref("ancestry", person.id, (proportions?.file ?? sources[0])?.id));
</script>

<section class="summary" aria-label="Ancestry and lineage results">
  <div class="summary-head">
    <h2>Lineage</h2>
    {#if lineageSource}<a href={guidedFileHref("ancestry", person.id, lineageSource.id)}>Lineage details</a>{/if}
  </div>
  {#if !lineageSource}
    <p class="sheet empty">No compatible sequencing file for lineage. A DNA-test kit can estimate proportions, not haplogroups.</p>
  {:else}
    <dl class="sheet lineage">
      {#each lineageOptions as line (line.op)}
        {@const entry = results.find(({ file, job }) => job.op === line.op && file.path && supportsLineage(file.path, line.key))}
        {@const haplogroup = entry?.job.result?.metrics?.haplogroup}
        <div>
          <dt>{line.title}</dt>
          {#if entry && typeof haplogroup === "string" && haplogroup}
            <dd><strong>{haplogroup}</strong> <a href={guidedFileHref("ancestry", person.id, entry.file.id)}>{entry.file.name}</a></dd>
          {:else if sources.some((file) => file.path && supportsLineage(file.path, line.key))}
            <dd>{loading ? "Looking for saved results…" : unavailable ? "No result confirmed." : "No saved result."}</dd>
          {:else}
            <dd>Needs a BAM, CRAM or VCF.</dd>
          {/if}
        </div>
      {/each}
    </dl>
  {/if}
  <div class="summary-head">
    <h2>Ancestry proportions</h2>
    <a href={proportionsHref}>{rows.length ? "Intervals and regions" : "Estimate proportions"}</a>
  </div>
  <div class="sheet empty">
    {#if proportions && rows.length}
      <AncestryBar {rows} />
      <ul class="shares" aria-label="Largest reported components">
        {#each rows.slice(0, 4) as row (row.label)}
          <li><strong>{percent.format(row.share)}</strong> {row.label}</li>
        {/each}
      </ul>
      <small>From {proportions.file.name} · reference populations, not ethnicity</small>
    {:else}
      <p>{loading ? "Looking for saved results…" : unavailable ? "No result confirmed." : "No saved ancestry result."}</p>
    {/if}
    {#if unavailable}<button type="button" class="quiet" onclick={retry}>Check saved results again</button>{/if}
  </div>
</section>

<style>
  .summary-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 8px; margin: 20px 0 8px; }
  h2 { margin: 0; font-size: 16px; }
  a { color: var(--c-primary); font-size: 13px; overflow-wrap: anywhere; }
  .empty, .lineage { padding: 10px 14px; margin: 0; }
  .empty p, dd { margin: 0; }
  .lineage { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr)); gap: 10px 16px; }
  dt { color: var(--c-text-2); font-size: 13px; }
  dd strong { font-size: 18px; margin-inline-end: 6px; }
  .shares { display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 0 0 4px; padding: 0; list-style: none; }
  .shares li { text-transform: capitalize; }
</style>
