<script lang="ts">
  import { message } from "../../locale.ts";
  import { ArrowRightLeft, ChevronRight, HeartPulse, ListChecks, Pill } from "@lucide/svelte";
  import WgseIcon from "../../icons/WgseIcon.svelte";
  import type { WgseIconName } from "../../icons/wgse-icons.ts";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { yDnaEligibility } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import { healthTasks } from "../../tasks/health.svelte.ts";
  import { canStartTask, personTaskHref, topTasks } from "../../tasks/person.ts";
  import type { TaskDefinition } from "../../tasks/registry.ts";
  import { taskHref, tasksHref, toolTaskHref } from "../../tasks/routes.ts";
  import { taskText } from "../../tasks/text.ts";
  import { derivedFiles, fileIssue, isDfasta, isMicroarray } from "./model.ts";

  type Icon = WgseIconName | typeof ListChecks;

  let {
    person,
    inventory,
    sources,
    jobs,
    transition,
    preferred,
  }: {
    person: Person;
    inventory: GenomeFile[];
    sources: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    transition?: Job;
    preferred?: GenomeFile;
  } = $props();
  const icons: Record<string, Icon> = {
    microarray: "microarray",
    haplogroups: "ancestry",
    yfull: "yfull-upload",
    convert: ArrowRightLeft,
    variants: "vcf",
    check: "coverage",
    align: "reference-genome",
    dfasta: "dfasta",
    annotate: HeartPulse,
    medicines: Pill,
    relatives: "relatives",
  };
  const alignments = $derived(sources.filter((file) => file.tag === "BAM" || file.tag === "CRAM"));
  const alignmentInputs = $derived(preferred ? [preferred] : alignments);
  const blockedAlignment = $derived(
    !alignments.length && person.files.some((file) => (file.tag === "BAM" || file.tag === "CRAM") && fileIssue(file))
  );
  const calls = $derived(sources.filter((file) => file.tag === "VCF" || file.tag === "gVCF"));
  const dfastaSources = $derived(sources.filter(isDfasta));
  const microarraySources = $derived(sources.filter(isMicroarray));
  const reads = $derived(person.files.filter((file) => file.tag === "FASTQ"));
  const exports = $derived(
    derivedFiles(person, inventory)
      .map((file) => (file.job ? jobs.get(file.job) : undefined))
      .find((job) => job?.op === "microarray/make" && job.status === "succeeded")
  );
  const callsOnly = $derived(calls.length > 0 && !alignments.length && !dfastaSources.length);
  const dfastaOnly = $derived(dfastaSources.length > 0 && !alignments.length && !calls.length);
  const microarrayOnly = $derived(
    microarraySources.length > 0 && !alignments.length && !calls.length && !dfastaSources.length
  );
  const yBlocked = $derived(yDnaEligibility("lineage/y", alignmentInputs[0] ?? calls[0] ?? dfastaSources[0]).blocked);
  const showYUnavailable = $derived(Boolean(yBlocked && (alignments.length || calls.length || dfastaSources.length)));
  const ready = (task: TaskDefinition) => {
    if (task.id === "microarray" || task.id === "dfasta" || task.id === "yfull") {
      return sources.some((file) => canStartTask(task, file));
    }
    return task.id !== "align" || !transition;
  };
  const shortList = $derived(
    topTasks([...sources, ...reads], { health: healthTasks.acknowledged, ready }).filter(
      (task) => !(task.id === "haplogroups" && !sources.length)
    )
  );

  const href = (task: TaskDefinition) => personTaskHref(task, person, [...sources, ...reads], preferred);

  function label(task: TaskDefinition) {
    return task.id === "microarray" && exports ? message("next.personTasks.makeAnotherExport") : task.name;
  }

  function note(task: TaskDefinition) {
    if (task.id === "microarray" && transition) return message("next.personTasks.useAvailableFile");
    if (task.id === "haplogroups" && yBlocked) return message("next.personTasks.mtdnaAndReferencePopulations");
    return task.about;
  }
</script>

{#snippet taskIcon(icon: Icon)}
  {#if typeof icon === "string"}
    <WgseIcon name={icon} size={16} aria-hidden="true" />
  {:else}
    {@const Lucide = icon}
    <Lucide size={16} aria-hidden="true" />
  {/if}
{/snippet}

{#snippet item(target: string, name: string, detail: string, icon: Icon)}
  <a href={target} class="sheet-row" aria-label={name}>
    {@render taskIcon(icon)}
    <span><strong>{name}</strong><small>{detail}</small></span>
    <ChevronRight size={16} aria-hidden="true" />
  </a>
{/snippet}

{#snippet afterFix(name: string, detail: string, icon: Icon)}
  <div class="sheet-row waiting-task">
    {@render taskIcon(icon)}
    <span><strong>{name}</strong><small>{detail}</small></span>
  </div>
{/snippet}

<aside class="person-section">
  <div class="person-section-head">
    <h2>
      {callsOnly
        ? message("next.personTasks.doWithVcf")
        : dfastaOnly
          ? message("next.personTasks.doWithDfasta")
          : microarrayOnly
            ? message(
                microarraySources.length > 1
                  ? "next.personTasks.doWithMicroarrayPlural"
                  : "next.personTasks.doWithMicroarray"
              )
            : reads.length && !sources.length && !blockedAlignment
              ? message("next.personTasks.whatYouCanDo")
              : text.doWithGenome}
    </h2>
  </div>
  <div class="sheet sheet-rows person-options">
    {#if exports}
      {@render item(jobHref(exports.id), text.dnaReady, text.dnaTest, "microarray")}
    {/if}
    {#if microarrayOnly}
      {@const singleMicroarray = microarraySources.length === 1 ? microarraySources[0] : undefined}
      {@render item(
        toolTaskHref("chip-info", { person, file: singleMicroarray }),
        message("next.personTasks.microarrayInfo"),
        message("next.personTasks.microarrayInfoNote"),
        "microarray"
      )}
      {@render item(
        microarraySources.length >= 2
          ? taskHref("raw-data", { tool: "compare-raw", person, sources: microarraySources.slice(0, 2) })
          : toolTaskHref("compare-raw", { person, file: singleMicroarray }),
        message("next.personTasks.microarrayCompare"),
        message("next.personTasks.microarrayCompareNote"),
        "microarray"
      )}
      {@render item(
        toolTaskHref("liftover-raw", { person, file: singleMicroarray }),
        message("next.personTasks.microarrayLiftover"),
        message("next.personTasks.microarrayLiftoverNote"),
        "reference-genome"
      )}
      {#if microarraySources.length >= 2}
        {@render item(
          toolTaskHref("merge-raw", { person }),
          message("next.personTasks.microarrayMerge"),
          message("next.personTasks.microarrayMergeNote"),
          "microarray"
        )}
      {/if}
    {/if}
    {#if dfastaSources.length}
      {@const singleDfasta = dfastaSources.length === 1 ? dfastaSources[0] : undefined}
      {@render item(
        toolTaskHref("file-info", { person, file: singleDfasta, op: "inspect" }),
        message("next.personTasks.dfastaInfo"),
        message("next.personTasks.dfastaInfoNote"),
        "dfasta"
      )}
      {@render item(
        toolTaskHref("dfasta-compare", { person, file: singleDfasta }),
        message("next.personTasks.dfastaCompare"),
        message("next.personTasks.dfastaCompareNote"),
        "dfasta"
      )}
      {@render item(
        toolTaskHref("dfasta-phase", { person, file: singleDfasta }),
        message("next.personTasks.dfastaPhase"),
        message("next.personTasks.dfastaPhaseNote"),
        "dfasta"
      )}
      {@render item(
        toolTaskHref("diploid-consensus", { person, file: singleDfasta, op: "consensus/to-gvcf" }),
        message("next.personTasks.dfastaToGvcf"),
        message("next.personTasks.dfastaToGvcfNote"),
        "vcf"
      )}
    {/if}
    {#each shortList as task (task.id)}
      {@render item(href(task), label(task), note(task), icons[task.id] ?? ListChecks)}
      {#if task.id === "haplogroups" && showYUnavailable}
        {@render item(
          toolTaskHref("mt-haplogroup", {
            person,
            file:
              [...alignmentInputs, ...calls, ...dfastaSources].length === 1
                ? [...alignmentInputs, ...calls, ...dfastaSources][0]
                : undefined,
          }),
          "Find mtDNA haplogroup",
          "Use mitochondrial DNA instead",
          "mtdna"
        )}
      {/if}
    {/each}
    {#if dfastaOnly && healthTasks.acknowledged}
      {@render item(
        toolTaskHref("pgs", { person, file: dfastaSources.length === 1 ? dfastaSources[0] : undefined }),
        message("next.personTasks.dfastaPgs"),
        message("next.personTasks.dfastaPgsNote"),
        HeartPulse
      )}
    {/if}
    {#if transition && !exports}
      <p class="task-after">{message("next.ui.routes.personTasks.after-the-realign")}</p>
      {@render item(
        jobHref(transition.id),
        message("next.personTasks.followRealign"),
        message("next.personTasks.followRealignNote"),
        "genome"
      )}
    {:else if blockedAlignment}
      <p class="task-after">{message("next.ui.routes.personTasks.after-the-fix")}</p>
      {#if !callsOnly && !exports}{@render afterFix(
          text.makeDna,
          message("next.personTasks.makeDnaNote"),
          "microarray"
        )}{/if}
      {@render afterFix(message("next.personTasks.callVariants"), message("next.personTasks.callVariantsNote"), "vcf")}
      {@render afterFix(message("next.personTasks.convert"), message("next.personTasks.convertNote"), ArrowRightLeft)}
    {/if}
  </div>
  {#if showYUnavailable}
    <details class="person-more-tasks">
      <summary>{message("next.personTasks.moreTasks")}</summary>
      <div class="sheet sheet-rows person-options">
        {@render afterFix(
          message("next.personTasks.yDnaUnavailable"),
          message("next.personTasks.yDnaNotApplicable"),
          "y-chromosome"
        )}
      </div>
    </details>
  {/if}
  <a class="person-more" href={tasksHref(person)}>{taskText.moreFor(person.name)}</a>
</aside>

<style>
  .person-options .sheet-row {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: start;
    gap: 8px 14px;
    text-decoration: none;
    font-size: 13px;
  }
  .person-options a:hover {
    background: var(--c-surface-2);
  }
  .person-options a > :last-child {
    align-self: center;
  }
  .person-options small {
    display: block;
    font-size: 13px;
    color: var(--c-text-2);
    margin-block-start: 2px;
  }
  .task-after {
    margin: 0;
    padding: 6px 12px;
    background: var(--c-surface-2);
    font-size: 12px;
  }
  .waiting-task {
    color: var(--c-text-2);
  }
  .person-more-tasks {
    margin-block-start: var(--sp-2);
  }
  .person-more-tasks > summary {
    cursor: pointer;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    inline-size: fit-content;
  }
  .person-more-tasks > summary:hover {
    color: var(--c-text);
  }
  .person-more-tasks > .person-options {
    margin-block-start: var(--sp-2);
  }
  .person-more {
    display: inline-block;
    margin-block-start: var(--sp-2);
  }
</style>
