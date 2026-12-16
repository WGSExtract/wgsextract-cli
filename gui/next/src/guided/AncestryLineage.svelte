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
<<<<<<< HEAD
  import { preferredLineage, yHaplogroupDisplay, yMarkerEvidence, yQcDetails } from "../y-result.ts";
=======
  import { preferredLineage } from "../y-result.ts";
  import { text } from "../strings.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
>>>>>>> topic/term-tooltip-audit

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
  <div class="lineage-heading">
    <h2 id="guided-lineage">{message("next.ui.guided.ancestryLineage.lineage")}</h2>
    <span class="lineage-term">
      <TermLink
        mode="tooltip"
        term="haplogroup"
        definition={message("next.ui.guided.ancestryLineage.a-haplogroup-is-a-branch-of")}
      />
    </span>
  </div>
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
        {@const yCall =
          line.key === "y" && typeof haplogroup === "string" && haplogroup ? yHaplogroupDisplay(haplogroup) : undefined}
        {@const yEvidence = line.key === "y" && result?.metrics ? yMarkerEvidence(result.metrics) : undefined}
        {@const hasYEvidence = Boolean(
          yCall?.exclusions ||
          yEvidence?.summary ||
          yEvidence?.terminalAncestral ||
          (line.key === "y" && yQcDetails(result?.metrics).length > 0)
        )}
        {@const displayCall = yCall?.label ?? (typeof haplogroup === "string" ? haplogroup : "")}
        {@const hasScore =
          line.key === "mt" && (typeof score === "number" || (typeof score === "string" && Boolean(score)))}
        {@const hasMarker = typeof marker === "string" && Boolean(marker)}
        {@const hasMeta = hasScore || hasMarker || validMarkers !== undefined || Boolean(tree)}
        {@const hasFooter = Boolean(saved || blocked || supported)}
        <div class="lineage" data-line={line.key}>
          <h3 id={line.key === "mt" ? "guided-maternal-line" : undefined} tabindex="-1">
            {line.title} <small>{line.description}</small>
          </h3>
          <div class="lineage-body">
            {#if typeof haplogroup === "string" && haplogroup}
              <div class="lineage-call" data-long={displayCall.length > 14 ? "" : undefined}>
                {#if line.key === "y"}
                  <YHaplogroup
                    value={haplogroup}
                    note={yResultForceNote(saved)}
                    metrics={result?.metrics}
                    part="call"
                  />
                {:else}
                  <strong class="guided-haplogroup"><bdi>{haplogroup}</bdi></strong>
                {/if}
              </div>
              {#if historic}<p class="lineage-note">{historic}</p>{/if}
              {#if result?.metrics?.synthetic_preview === true}
                <p class="lineage-note">
                  {message("next.ui.guided.ancestryLineage.synthetic-preview-result")}
                </p>
              {/if}
              {#if hasMeta}
                <dl class="lineage-meta">
                  {#if hasScore}
                    <div>
                      <dt>{message("next.ui.guided.ancestryLineage.quality-score")}</dt>
                      <dd>{score}</dd>
                    </div>
                  {/if}
                  {#if hasMarker}
                    <div>
                      <dt>{message("next.ui.guided.ancestryLineage.reported-marker")}</dt>
                      <dd><code>{marker}</code></dd>
                    </div>
                  {/if}
                  {#if validMarkers !== undefined}
                    <div>
                      <dt>{message("next.ui.guided.ancestryLineage.valid-markers")}</dt>
                      <dd>{formatNumber(validMarkers)}</dd>
                    </div>
                  {/if}
                  {#if tree}
                    <div>
                      <dt>{message("next.ui.guided.ancestryLineage.tree")}</dt>
                      <dd>{tree}</dd>
                    </div>
                  {/if}
                </dl>
              {/if}
              {#if line.key === "y" && hasYEvidence}
                <div class="lineage-evidence">
                  <YHaplogroup
                    value={haplogroup}
                    note={yResultForceNote(saved)}
                    metrics={result?.metrics}
                    part="evidence"
                  />
                </div>
              {/if}
              <LineageExternalLinks op={line.op} metrics={result?.metrics} />
            {:else if blocked}
              <p class="lineage-empty">{message("next.ui.guided.ancestryLineage.y-dna-analysis-is-unavailable")}</p>
            {:else if !source}
              <p class="lineage-empty">{message("next.ui.guided.ancestryLineage.choose-a-source-to-see-lineage")}</p>
            {:else if !supported}
              <p class="lineage-empty">{message("next.ui.guided.ancestryLineage.use-a-bam-cram-or-vcf")}</p>
            {:else if lookup.state === "ready"}
              <p class="lineage-empty">
                {message("next.ui.guided.ancestryLineage.no-saved-lineage-result-matches-this")}
              </p>
            {:else}
              <p class="lineage-empty">
                {message("next.ui.guided.ancestryLineage.no-lineage-result-loaded-for-this")}
              </p>
            {/if}
            {#if blocked && !historic}
              <p class="lineage-note">{blocked}</p>
            {/if}
            {#if line.key === "y" && yWarning}<p class="notice">{yWarning}</p>{/if}
          </div>
          {#if hasFooter}
            <div class="lineage-footer">
              {#if saved}
                <a class="ui-button" data-size="small" href={jobLink(saved.id)}>
                  {message("next.ui.guided.ancestryLineage.view-saved-lineage-result")}
                </a>
              {/if}
              {#if blocked}
                <button
                  type="button"
                  class="ui-button"
                  data-size="small"
                  onclick={() => document.getElementById("guided-maternal-line")?.focus()}
                >
                  {message("next.ui.guided.ancestryLineage.use-mtdna-instead")}
                </button>
              {/if}
              {#if saved && !blocked}
                <details class="lineage-run">
                  <summary>{message("next.ui.guided.ancestryLineage.run-again")}</summary>
                  <div class="lineage-run-body">
                    <GuidedRun
                      op={line.op}
                      {params}
                      {runs}
                      buttonKind="secondary"
                      buttonSize="small"
                      label={message("next.ui.guided.ancestryLineage.run-lineage-again")}
                    />
                  </div>
                </details>
              {:else if !saved && supported && !blocked}
                <div class="lineage-footer-run">
                  <GuidedRun
                    op={line.op}
                    {params}
                    {runs}
                    label={message("next.ui.guided.ancestryLineage.find-value1-haplogroup", {
                      value1: line.key === "y" ? "Y-DNA" : "mtDNA",
                    })}
                  />
                </div>
              {/if}
            </div>
          {/if}
        </div>
      {/each}
    </div>
  {/if}
</section>
