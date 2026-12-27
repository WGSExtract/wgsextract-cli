<script lang="ts">
  import { message } from "../../locale.ts";
  import { ChevronRight } from "@lucide/svelte";
  import TaskIcon from "../../tasks/TaskIcon.svelte";
  import { taskIconFor, type TaskIconDefinition } from "../../tasks/icons.ts";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { yDnaEligibility } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import { healthTasks } from "../../tasks/health.svelte.ts";
  import { canStartTask, personTaskHref, topTasks } from "../../tasks/person.ts";
  import { taskById, type TaskDefinition } from "../../tasks/registry.ts";
  import { taskHref, tasksHref, toolTaskHref } from "../../tasks/routes.ts";
  import { taskText } from "../../tasks/text.ts";
  import { derivedFiles, fileIssue, isCfasta, isMicroarray } from "./model.ts";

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
  const alignments = $derived(sources.filter((file) => file.tag === "BAM" || file.tag === "CRAM"));
  const alignmentInputs = $derived(preferred ? [preferred] : alignments);
  const blockedAlignment = $derived(
    !alignments.length && person.files.some((file) => (file.tag === "BAM" || file.tag === "CRAM") && fileIssue(file))
  );
  const calls = $derived(sources.filter((file) => file.tag === "VCF" || file.tag === "gVCF"));
  const cfastaSources = $derived(sources.filter(isCfasta));
  const microarraySources = $derived(sources.filter(isMicroarray));
  const reads = $derived(person.files.filter((file) => file.tag === "FASTQ"));
  const exports = $derived(
    derivedFiles(person, inventory)
      .map((file) => (file.job ? jobs.get(file.job) : undefined))
      .find((job) => job?.op === "microarray/make" && job.status === "succeeded")
  );
  const sharedDnaTask = taskById("shared-dna");
  const sharedDnaLink = $derived.by(() => {
    if (!sharedDnaTask || !sources.some((file) => canStartTask(sharedDnaTask, file))) return;
    // A microarray file needs no marker panel, so it is the better default.
    const files = microarraySources.length === 1 ? microarraySources : sources;
    return personTaskHref(sharedDnaTask, person, files);
  });
  const callsOnly = $derived(calls.length > 0 && !alignments.length && !cfastaSources.length);
  const cfastaOnly = $derived(cfastaSources.length > 0 && !alignments.length && !calls.length);
  const microarrayOnly = $derived(
    microarraySources.length > 0 && !alignments.length && !calls.length && !cfastaSources.length
  );
  const yBlocked = $derived(yDnaEligibility("lineage/y", alignmentInputs[0] ?? calls[0] ?? cfastaSources[0]).blocked);
  const showYUnavailable = $derived(Boolean(yBlocked && (alignments.length || calls.length || cfastaSources.length)));
  const ready = (task: TaskDefinition) => {
    if (task.id === "microarray" || task.id === "cfasta" || task.id === "yfull") {
      return sources.some((file) => canStartTask(task, file));
    }
    return task.id !== "align" || !transition;
  };
  const shortList = $derived(
    topTasks([...sources, ...reads], { health: healthTasks.acknowledged, ready }).filter(
      (task) => !(task.id === "haplogroups" && !sources.length)
    )
  );
  const showAfterFix = $derived(blockedAlignment && (!transition || Boolean(exports)));
  const hasPrimaryRows = $derived(
    Boolean(exports || microarrayOnly || cfastaSources.length || shortList.length || sharedDnaLink || showAfterFix)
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

{#snippet item(target: string, name: string, detail: string, icon: TaskIconDefinition)}
  <a href={target} class="sheet-row" aria-label={name}>
    <TaskIcon {icon} />
    <span><strong>{name}</strong><small>{detail}</small></span>
    <ChevronRight size={16} aria-hidden="true" />
  </a>
{/snippet}

{#snippet afterFix(name: string, detail: string, icon: TaskIconDefinition)}
  <div class="sheet-row waiting-task">
    <TaskIcon {icon} />
    <span><strong>{name}</strong><small>{detail}</small></span>
  </div>
{/snippet}

<aside class="person-section" class:person-task-panel={hasPrimaryRows || showYUnavailable}>
  {#if hasPrimaryRows}
    <div class="person-section-head">
      <h2>
        {callsOnly
          ? message("next.personTasks.doWithVcf")
          : cfastaOnly
            ? message("next.personTasks.doWithCfasta")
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
            taskIconFor("raw-data")
          )}
        {/if}
      {/if}
      {#if cfastaSources.length}
        {@const singleCfasta = cfastaSources.length === 1 ? cfastaSources[0] : undefined}
        {@render item(
          toolTaskHref("file-info", { person, file: singleCfasta, op: "inspect" }),
          message("next.personTasks.cfastaInfo"),
          message("next.personTasks.cfastaInfoNote"),
          "cfasta"
        )}
        {@render item(
          toolTaskHref("cfasta-compare", { person, file: singleCfasta }),
          message("next.personTasks.cfastaCompare"),
          message("next.personTasks.cfastaCompareNote"),
          "cfasta"
        )}
        {@render item(
          toolTaskHref("cfasta-phase", { person, file: singleCfasta }),
          message("next.personTasks.cfastaPhase"),
          message("next.personTasks.cfastaPhaseNote"),
          "cfasta"
        )}
        {@render item(
          toolTaskHref("consensus-fasta", { person, file: singleCfasta, op: "consensus/to-gvcf" }),
          message("next.personTasks.cfastaToGvcf"),
          message("next.personTasks.cfastaToGvcfNote"),
          "vcf"
        )}
      {/if}
      {#each shortList as task (task.id)}
        {@render item(href(task), label(task), note(task), taskIconFor(task.id))}
        {#if task.id === "haplogroups" && showYUnavailable}
          {@render item(
            toolTaskHref("mt-haplogroup", {
              person,
              file:
                [...alignmentInputs, ...calls, ...cfastaSources].length === 1
                  ? [...alignmentInputs, ...calls, ...cfastaSources][0]
                  : undefined,
            }),
            message("next.personTasks.findMt"),
            message("next.personTasks.findMtNote"),
            "mtdna"
          )}
        {/if}
      {/each}
      {#if cfastaOnly && healthTasks.acknowledged}
        {@render item(
          toolTaskHref("pgs", { person, file: cfastaSources.length === 1 ? cfastaSources[0] : undefined }),
          message("next.personTasks.cfastaPgs"),
          message("next.personTasks.cfastaPgsNote"),
          taskIconFor("pgs")
        )}
      {/if}
      {#if sharedDnaLink}
        {@render item(
          sharedDnaLink,
          message("next.personTasks.sharedDna"),
          message("next.personTasks.sharedDnaNote"),
          taskIconFor("shared-dna")
        )}
      {/if}
      {#if showAfterFix}
        <p class="task-after">{message("next.ui.routes.personTasks.after-the-fix")}</p>
        {#if !callsOnly && !exports}{@render afterFix(
            text.makeDna,
            message("next.personTasks.makeDnaNote"),
            taskIconFor("microarray")
          )}{/if}
        {@render afterFix(
          message("next.personTasks.callVariants"),
          message("next.personTasks.callVariantsNote"),
          taskIconFor("variants")
        )}
        {@render afterFix(
          message("next.personTasks.convert"),
          message("next.personTasks.convertNote"),
          taskIconFor("convert")
        )}
      {/if}
    </div>
  {/if}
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
