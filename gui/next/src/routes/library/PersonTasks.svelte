<script lang="ts">
  import { message } from "../../locale.ts";
  import { ArrowRightLeft, ChevronRight, HeartPulse, Pill, SlidersHorizontal, Table2 } from "@lucide/svelte";
  import WgseIcon from "../../icons/WgseIcon.svelte";
  import type { WgseIconName } from "../../icons/wgse-icons.ts";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { yDnaEligibility } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import {
    canMakeDfasta,
    canMakeDna,
    canMakeYfull,
    derivedFiles,
    fileIssue,
    guidedFileHref,
    toolFileHref,
  } from "./model.ts";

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
  const coverageInputs = $derived(alignmentInputs.filter(({ depth }) => depth == null));
  const blockedAlignment = $derived(
    !alignments.length && person.files.some((file) => (file.tag === "BAM" || file.tag === "CRAM") && fileIssue(file))
  );
  const calls = $derived(sources.filter((file) => file.tag === "VCF" || file.tag === "gVCF"));
  const dfastaFiles = $derived(person.files.filter(canMakeDfasta));
  const dfastaInputs = $derived(preferred && canMakeDfasta(preferred) ? [preferred] : dfastaFiles);
  const yfullFiles = $derived(person.files.filter(canMakeYfull));
  const yfullInputs = $derived(preferred && canMakeYfull(preferred) ? [preferred] : yfullFiles);
  const reads = $derived(person.files.filter((file) => file.tag === "FASTQ"));
  const exports = $derived(
    derivedFiles(person, inventory)
      .map((file) => (file.job ? jobs.get(file.job) : undefined))
      .find((job) => job?.op === "microarray" && job.status === "succeeded")
  );
  const callsOnly = $derived(calls.length > 0 && !alignments.length);
  const id = $derived(encodeURIComponent(person.id));
  const yBlocked = $derived(yDnaEligibility("lineage/y-haplogroup", alignmentInputs[0] ?? calls[0]).blocked);
</script>

{#snippet taskIcon(icon: WgseIconName | typeof Table2)}
  {#if typeof icon === "string"}
    <WgseIcon name={icon} size={16} aria-hidden="true" />
  {:else}
    {@const Icon = icon}
    <Icon size={16} aria-hidden="true" />
  {/if}
{/snippet}

{#snippet item(href: string, label: string, note: string, icon: WgseIconName | typeof Table2)}
  <a {href} class="sheet-row" aria-label={label}>
    {@render taskIcon(icon)}
    <span><strong>{label}</strong><small>{note}</small></span>
    <ChevronRight size={14} aria-hidden="true" />
  </a>
{/snippet}

{#snippet afterFix(label: string, note: string, icon: WgseIconName | typeof Table2)}
  <div class="sheet-row waiting-task">
    {@render taskIcon(icon)}
    <span><strong>{label}</strong><small>{note}</small></span>
  </div>
{/snippet}

<aside class="person-section">
  <div class="person-section-head">
    <h2>
      {callsOnly
        ? "Do with this VCF"
        : reads.length && !sources.length && !blockedAlignment
          ? "What you can do"
          : text.doWithGenome}
    </h2>
  </div>
  <div class="sheet sheet-rows person-options">
    {#if exports}
      {@render item(jobHref(exports.id), text.dnaReady, text.dnaTest, "microarray")}
    {/if}
    {#if sources.some(canMakeDna)}
      {@render item(
        `#dna-test/${id}`,
        exports ? "Make another export" : text.dnaTest,
        transition ? "Use a currently available file" : "Make formats for DNA-testing services",
        "microarray"
      )}
    {/if}
    {#if dfastaFiles.length}
      {@render item(
        toolFileHref("diploid-consensus", person, dfastaInputs),
        message("next.personTasks.dfasta"),
        message("next.personTasks.dfastaNote"),
        "dfasta"
      )}
    {/if}
    {#if yfullFiles.length}
      {@render item(
        toolFileHref("yfull", person, yfullInputs),
        message("next.personTasks.yfull"),
        message("next.personTasks.yfullNote"),
        "yfull-upload"
      )}
    {/if}
    {#if alignments.length}
      {@render item(
        guidedFileHref("convert", person.id, alignmentInputs.length === 1 ? alignmentInputs[0].id : undefined),
        "Convert",
        "Make a BAM, CRAM or FASTQ",
        ArrowRightLeft
      )}
      {@render item(
        toolFileHref("call-variants", person, alignmentInputs),
        "Call variants",
        "Make a VCF of where the genome differs",
        "vcf"
      )}
      {#if coverageInputs.length}
        {@render item(
          toolFileHref("coverage-sample", person, coverageInputs),
          text.estimateDepth,
          "Sample depth across the alignment",
          "coverage"
        )}
      {/if}
      {#if !transition}
        {@render item(
          toolFileHref("realign", person, alignmentInputs),
          "Realign to another reference",
          "Align reads against a different reference",
          "reference-genome"
        )}
      {/if}
    {/if}
    {#if reads.length}
      {@render item(
        toolFileHref("align", person, reads),
        text.alignJob,
        "Map the reads to a reference genome",
        "reference-genome"
      )}
    {/if}
    {#if sources.length}
      {@render item(
        guidedFileHref("ancestry", person.id, preferred?.id ?? (sources.length === 1 ? sources[0].id : undefined)),
        text.ancestry,
        yBlocked ? "mtDNA lineage and reference populations" : "Lineage and reference populations",
        "ancestry"
      )}
      {#if yBlocked && (alignments.length || calls.length)}
        {@render afterFix("Y-DNA unavailable", yBlocked, "y-chromosome")}
        {@render item(
          toolFileHref("mt-haplogroup", person, [...alignmentInputs, ...calls]),
          "Find mtDNA haplogroup",
          "Use mitochondrial DNA instead",
          "mtdna"
        )}
      {/if}
    {/if}
    {#if callsOnly}
      {@render item(
        toolFileHref("clinvar", person, calls),
        "Health-related variants",
        "Annotate calls against local ClinVar data",
        HeartPulse
      )}
      {@render item(
        toolFileHref("pharmacogenomics", person, calls),
        "Medicines and genes",
        "Open the pharmacogenomics tool",
        Pill
      )}
      {@render item(
        toolFileHref("variant-table", person, calls),
        "Variant table",
        "Review the calls in a table",
        Table2
      )}
      {@render item(
        toolFileHref("relatedness", person, calls),
        "Compare with family",
        "Start a relatedness comparison",
        "relatives"
      )}
    {/if}
    {@render item("#tools", text.allTools, "Quality checks, annotation, extracts", SlidersHorizontal)}
    {#if transition && !exports}
      <p class="task-after">{message("next.ui.routes.personTasks.after-the-realign")}</p>
      {@render item(jobHref(transition.id), "Follow the realign", "Use the new alignment once it’s verified", "genome")}
    {:else if blockedAlignment}
      <p class="task-after">{message("next.ui.routes.personTasks.after-the-fix")}</p>
      {#if !callsOnly && !exports}{@render afterFix(
          text.makeDna,
          "Make formats for DNA-testing services",
          "microarray"
        )}{/if}
      {@render afterFix("Call variants", "Make a VCF of where the genome differs", "vcf")}
      {@render afterFix("Convert", "Make a BAM, CRAM or FASTQ", ArrowRightLeft)}
    {/if}
  </div>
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
</style>
