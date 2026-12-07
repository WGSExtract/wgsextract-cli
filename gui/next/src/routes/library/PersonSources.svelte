<script lang="ts">
  import { Info } from "@lucide/svelte";
  import { fraction, type Job } from "../../jobs/api.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import FileRow from "./FileRow.svelte";
  import { fileIssue, isAlignment, isVariant, listedFileGroups } from "./model.ts";

  let {
    person,
    files,
    review,
    unlist,
    toggleOrigin,
    moveFile,
    openViewer,
    preferred,
    jobs,
    work,
    showCoverage,
  }: {
    person: Person;
    files: GenomeFile[];
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    toggleOrigin?: (file: GenomeFile) => void;
    moveFile?: (file: GenomeFile) => void;
    openViewer?: OpenViewer;
    preferred?: GenomeFile;
    jobs: ReadonlyMap<string, Job>;
    work?: Job;
    showCoverage: (id: string) => void;
  } = $props();
  const callsOnly = $derived(files.some(isVariant) && !files.some(isAlignment));
  const mixed = $derived(files.some((file) => file.tag === "RAW") && files.some(isAlignment));
  const alignmentInUse = $derived(
    preferred ?? files.find((file) => isAlignment(file) && file.status === "ready" && !fileIssue(file))
  );
  const readsNote = $derived(
    alignmentInUse
      ? message("next.ui.routes.personSources.raw-reads-with-alignment", { file: alignmentInUse.name })
      : message("next.ui.routes.personSources.raw-reads-without-alignment")
  );
</script>

<ul class="sheet sheet-rows source-files">
  {#each listedFileGroups(files) as { group, copy } (group.files[0].id)}
    {@const file = group.files[0]}
    {@const pending = copy?.status === "being_made" ? copy : file}
    {@const job = pending.job ? jobs.get(pending.job) : undefined}
    <li>
      <FileRow
        {group}
        {copy}
        {person}
        preferred={preferred?.id === file.id}
        ancestry={file.tag === "RAW" || (mixed && isAlignment(file))}
        helper={file.tag === "FASTQ" ? readsNote : undefined}
        {job}
        fraction={fraction(work?.id === job?.id ? work?.progress : job?.progress)}
        {showCoverage}
        {openViewer}
        {review}
        {unlist}
        {toggleOrigin}
        {moveFile}
      />
    </li>
  {/each}
</ul>
{#if mixed}
  <details class="source-lesson">
    <summary>{message("next.ui.routes.personSources.a-kit-and-a-genome-what")}</summary>
    <p>
      {message("next.ui.routes.personSources.a-kit-checks-a-fixed-set")}
      <a href={learnHref("sequencing", "sample")}>
        {message("next.ui.routes.personSources.microarrays-versus-sequencing")}
      </a>
    </p>
  </details>
{/if}
{#if callsOnly}
  <aside class="notice calls-note">
    <Info size={19} aria-hidden="true" />
    <div>
      <strong>{text.callsSource}</strong>
      <p>{message("next.ui.routes.personSources.a-missing-site-isn-t-the")}</p>
      <details class="source-lesson">
        <summary>{message("next.ui.routes.personSources.what-s-a-vcf-and-when")}</summary>
        <p><a href={learnHref("variants", "missing")}>{text.variantSourceHelp}</a></p>
      </details>
    </div>
  </aside>
{/if}

<style>
  .source-files {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .calls-note {
    align-items: flex-start;
    background: var(--c-surface);
    border-color: var(--c-border);
    color: var(--c-text);
    margin-block-start: var(--sp-2);
  }
  .calls-note :global(svg) {
    flex: none;
    color: var(--v2-y);
  }
  .calls-note p {
    margin: 0;
    font-size: var(--fs-sm);
  }
  .calls-note .source-lesson {
    border: 0;
    padding: 0;
    margin-block-start: var(--sp-2);
  }
  .source-lesson {
    border-block-start: 1px solid var(--c-border);
    margin-block-start: var(--sp-2);
    padding-block-start: var(--sp-2);
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  summary {
    cursor: pointer;
  }
</style>
