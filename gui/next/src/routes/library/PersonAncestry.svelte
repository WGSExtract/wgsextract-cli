<script lang="ts">
  import { message } from "../../locale.ts";
  import { ancestryRows, lineageOptions, percent, reportedTree, supportsLineage } from "../../guided/ancestry.ts";
  import AncestryBar from "../../guided/AncestryBar.svelte";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { historicYResultNotice, maternalTool, yDnaEligibility, yResultForceNote } from "../../sample-sex.ts";
  import { preferredLineage } from "../../y-result.ts";
  import YHaplogroup from "../../components/YHaplogroup.svelte";
  import { jobHref } from "../../jobs/format.ts";
  import { guidedFileHref, lineageEvidence } from "./model.ts";

  let {
    person,
    sources,
    results,
    loading,
    unavailable,
    retry,
  }: {
    person: Person;
    sources: GenomeFile[];
    results: { file: GenomeFile; job: SavedResult }[];
    loading: boolean;
    unavailable: boolean;
    retry: () => void;
  } = $props();
  const proportions = $derived(results.find(({ job }) => job.op === "qc/ancestry"));
  const rows = $derived(ancestryRows(proportions?.job.result?.metrics ?? {}, 7));
  const lineageSource = $derived(sources.find((file) => file.path && supportsLineage(file.path, "y")));
  const yBlocked = $derived(yDnaEligibility("lineage/y-haplogroup", lineageSource).blocked);
  const savedOnly = $derived(proportions && !sources.includes(proportions.file));
  const proportionsHref = $derived(
    savedOnly && proportions
      ? jobHref(proportions.job.id)
      : sources.length
        ? guidedFileHref("ancestry", person.id, (proportions?.file ?? sources[0]).id)
        : undefined
  );
</script>

<section class="summary" aria-label={message("next.ui.routes.personAncestry.ancestry-and-lineage-results")}>
  <div class="summary-head">
    <h2>{message("next.ui.routes.personAncestry.lineage")}</h2>
    {#if lineageSource}<a
        class="ui-button"
        data-size="small"
        href={guidedFileHref("ancestry", person.id, lineageSource.id)}
      >
        {message("next.ui.routes.personAncestry.lineage-details")}
      </a>{/if}
  </div>
  {#if !lineageSource && !results.some(({ job }) => lineageOptions.some(({ op }) => op === job.op))}
    <p class="sheet empty">
      {message("next.ui.routes.personAncestry.no-sequencing-file-is-ready-for")}
    </p>
  {:else}
    <dl class="sheet lineage">
      {#each lineageOptions as line (line.op)}
        {@const entry = preferredLineage(
          results.filter(({ file, job }) => job.op === line.op && file.path && supportsLineage(file.path, line.key)),
          person,
          loading
        )}
        {@const haplogroup = entry?.job.result?.metrics?.haplogroup}
        {@const historic = entry && historicYResultNotice(entry.job, person, entry.file)}
        <div>
          <dt>
            <span class="line-dot" class:paternal={line.key === "y"}></span><strong>{line.title}</strong>
            {line.description}
          </dt>
          {#if entry && historic}
            <dd>
              {historic} <a href={jobHref(entry.job.id)}>{message("next.ui.routes.personAncestry.view-anyway")}</a>
            </dd>
          {:else if entry && typeof haplogroup === "string" && haplogroup}
            {@const metrics = entry.job.result?.metrics}
            {@const evidence = [
              reportedTree(entry.job.result?.details),
              ...lineageEvidence(metrics, line.key === "mt" ? line.score : undefined),
            ]
              .filter(Boolean)
              .join(" · ")}
            <dd>
              {#if line.key === "y"}<YHaplogroup
                  value={haplogroup}
                  note={yResultForceNote(entry.job)}
                  {metrics}
                  mode="compact"
                />
              {:else}<strong class="lineage-mt">{haplogroup}</strong>{/if}
              <small>
                {message("next.ui.routes.personAncestry.from")}
                <a
                  href={sources.includes(entry.file)
                    ? guidedFileHref("ancestry", person.id, entry.file.id)
                    : jobHref(entry.job.id)}
                >
                  {entry.file.name}
                </a>
              </small>
              {#if evidence}<small>{evidence}</small>{/if}
            </dd>
          {:else if line.key === "y" && yBlocked}
            <dd>{message("next.ui.routes.personAncestry.y-dna-analysis-is-unavailable")}</dd>
          {:else if sources.some((file) => file.path && supportsLineage(file.path, line.key))}
            <dd>
              {loading ? "Looking for saved results…" : unavailable ? "No result confirmed." : "No saved result."}
            </dd>
          {:else}
            <dd>{message("next.ui.routes.personAncestry.needs-a-bam-cram-or-vcf")}</dd>
          {/if}
          {#if line.key === "y" && yBlocked}
            <dd>
              {#if !historic}{yBlocked}
              {/if}{#if lineageSource}<a
                  class="ui-button"
                  data-size="small"
                  href={maternalTool(person.id, lineageSource.id)}
                >
                  {message("next.ui.routes.personAncestry.use-mtdna-instead")}
                </a>{/if}
            </dd>
          {/if}
        </div>
      {/each}
    </dl>
  {/if}
  <div class="summary-head">
    <h2>{message("next.ui.routes.personAncestry.ancestry-proportions")}</h2>
    {#if proportionsHref}<a class="ui-button" data-size="small" href={proportionsHref}>
        {savedOnly ? "View result" : rows.length ? "Intervals and regions" : "Estimate proportions"}
      </a>{/if}
  </div>
  <div class="sheet empty">
    {#if proportions && rows.length}
      <div class="proportions">
        <AncestryBar rows={rows.filter(({ share }) => share > 0)} />
      </div>
      <ul class="shares" aria-label={message("next.ui.routes.personAncestry.largest-reported-components")}>
        {#each rows.filter(({ share }) => share > 0).slice(0, 4) as row (row.label)}
          <li>{row.label} <strong>{percent.format(row.share)}</strong></li>
        {/each}
      </ul>
      <small>
        <strong>{message("next.ui.routes.personAncestry.not-an-ethnicity")}</strong>
        {message("next.ui.routes.personAncestry.these-are-shares-of-reference-populations")}
        {proportions.file.name}.
      </small>
    {:else}
      <p>
        {loading ? "Looking for saved results…" : unavailable ? "No result confirmed." : "No saved ancestry result."}
      </p>
    {/if}
    {#if unavailable}<button type="button" class="quiet" onclick={retry}>
        {message("next.ui.routes.personAncestry.check-saved-results-again")}
      </button>{/if}
  </div>
</section>

<style>
  .summary-head {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin: var(--section-gap) 0 var(--section-heading-gap);
  }
  h2 {
    margin: 0;
  }
  a:not(.ui-button) {
    color: var(--c-primary);
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .empty,
  .lineage {
    padding: 14px 16px;
    margin: 0;
    max-width: none;
  }
  .empty p,
  dd {
    margin: 0;
  }
  .lineage {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
    gap: 10px 16px;
  }
  dt {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0 7px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  dt strong {
    color: var(--c-text);
    font-size: 14px;
  }
  .line-dot {
    inline-size: 10px;
    block-size: 10px;
    border-radius: 2px;
    background: var(--v2-magenta);
  }
  .line-dot.paternal {
    background: var(--v2-cyan);
  }
  dd {
    margin-block-start: 5px;
  }
  dd strong {
    display: block;
    font: 700 24px/1.2 var(--font-mono);
    margin-block: 4px;
  }
  dd small {
    display: block;
    color: var(--c-text-2);
  }
  .shares {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 16px;
    margin: 0 0 4px;
    padding: 0;
    list-style: none;
  }
  .shares li {
    text-transform: capitalize;
  }
  .proportions :global(.ancestry-chart) {
    --c-primary: var(--v2-s1);
    --c-info: var(--v2-s2);
    --c-accent: var(--v2-s3);
    --c-warn: var(--v2-s4);
  }
  .proportions :global(.ancestry-chart span) {
    height: 18px;
  }
  .shares li::before {
    content: "";
    display: inline-block;
    vertical-align: baseline;
    width: 9px;
    height: 9px;
    margin-inline-end: 6px;
    border-radius: 2px;
    background: var(--v2-s1);
  }
  .shares li:nth-child(2)::before {
    background: var(--v2-s2);
  }
  .shares li:nth-child(3)::before {
    background: var(--v2-s3);
  }
  .shares li:nth-child(4)::before {
    background: var(--v2-s4);
  }
</style>
