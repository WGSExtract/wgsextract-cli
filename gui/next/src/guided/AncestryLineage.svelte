<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
  import { ancestrySource, lineageOptions, reportedTree, reportedYMarkerCount, supportsLineage } from "./ancestry.ts";
  import { runKey, runResult, type AncestryRun } from "./ancestry-jobs.ts";
  import GuidedRun from "./GuidedRun.svelte";
  import { jobLink, type Parameters } from "./operations.ts";
  import type { ResultLookup } from "./saved-results.svelte.ts";
  import LineageExternalLinks from "../components/LineageExternalLinks.svelte";
  import YHaplogroup from "../components/YHaplogroup.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { historicYResultNotice, yResultForceNote } from "../sample-sex.ts";
  import { preferredLineage } from "../y-result.ts";
  import { text } from "../strings.ts";

  let {
    input,
    installed,
    lookup,
    paramsByOp,
    runs,
    yBlocked,
    yWarning,
    person,
    file,
  }: {
    input: string;
    installed: boolean;
    lookup: ResultLookup;
    paramsByOp: Record<(typeof lineageOptions)[number]["op"], Parameters | undefined>;
    runs: Map<string, AncestryRun>;
    yBlocked?: string;
    yWarning?: string;
    person?: Person;
    file?: GenomeFile;
  } = $props();
  const source = $derived(ancestrySource(input));
</script>

<section class="guided-section" aria-labelledby="guided-lineage">
  <h2 id="guided-lineage">{message("next.ui.guided.ancestryLineage.lineage")}</h2>
  {#if source === "kit"}
    <div>
      <strong>{message("next.ui.guided.ancestryLineage.no-lineage-from-this-kit")}</strong>
      <p class="guided-note">
        {message("next.ui.guided.ancestryLineage.dna-test-files-can-estimate-proportions")}
      </p>
    </div>
  {:else}
    <div class="sheet guided-lines">
      {#each lineageOptions as line (line.key)}
        {@const params = paramsByOp[line.op]}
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
            {#if result?.metrics?.synthetic_preview === true}<p>
                {message("next.ui.guided.ancestryLineage.synthetic-preview-result")}
              </p>{/if}
            {#if line.key === "mt" && (typeof score === "number" || (typeof score === "string" && score))}
              <p><strong>{message("next.ui.guided.ancestryLineage.quality-score")}</strong> {score}</p>
            {/if}
            {#if typeof marker === "string" && marker}<p>
                <strong>{message("next.ui.guided.ancestryLineage.reported-marker")}</strong> <code>{marker}</code>
              </p>{/if}
            {#if validMarkers !== undefined}<p>{text.yPanelMarkers(formatNumber(validMarkers))}</p>{/if}
            {#if tree}<p><strong>{message("next.ui.guided.ancestryLineage.tree")}</strong> {tree}</p>{/if}
            <LineageExternalLinks op={line.op} metrics={result?.metrics} />
          {:else if blocked}
            <p>{message("next.ui.guided.ancestryLineage.y-dna-analysis-is-unavailable")}</p>
          {:else if !source}
            <p>{message("next.ui.guided.ancestryLineage.choose-a-source-to-see-lineage")}</p>
          {:else if !supported}
            <p>{message("next.ui.guided.ancestryLineage.use-a-bam-cram-or-vcf")}</p>
          {:else if lookup.state === "ready"}
            <p>{message("next.ui.guided.ancestryLineage.no-saved-lineage-result-matches-this")}</p>
          {:else}
            <p>{message("next.ui.guided.ancestryLineage.no-lineage-result-loaded-for-this")}</p>
          {/if}
          {#if blocked}
            {#if !historic}<p>{blocked}</p>{/if}
            <button
              type="button"
              class="ui-button"
              data-size="small"
              onclick={() => document.getElementById("guided-maternal-line")?.focus()}
            >
              {message("next.ui.guided.ancestryLineage.use-mtdna-instead")}
            </button>
          {/if}
          {#if line.key === "y" && yWarning}<p class="notice">{yWarning}</p>{/if}
          {#if saved}
            <a href={jobLink(saved.id)}>
              {historic
                ? message("next.ui.guided.ancestryLineage.view-anyway")
                : message("next.ui.guided.ancestryLineage.view-saved-lineage-result")}
            </a>
          {/if}
          {#if saved && !blocked}
            <details class="lineage-run">
              <summary>{message("next.ui.guided.ancestryLineage.run-again")}</summary>
              <GuidedRun
                op={line.op}
                {params}
                {runs}
                label={message("next.ui.guided.ancestryLineage.run-lineage-again")}
              />
            </details>
          {:else if !saved && supported && !blocked}
            <GuidedRun
              op={line.op}
              {params}
              {runs}
              label={message("next.ui.guided.ancestryLineage.find-value1-haplogroup", {
                value1: line.key === "y" ? "Y-DNA" : "mtDNA",
              })}
            />
          {/if}
        </div>
      {/each}
    </div>
  {/if}
  <details class="guided-more">
    <summary>{message("next.ui.guided.ancestryLineage.what-s-a-haplogroup")}</summary>
    <p>
      {message("next.ui.guided.ancestryLineage.a-haplogroup-is-a-branch-of")}
    </p>
  </details>
</section>
