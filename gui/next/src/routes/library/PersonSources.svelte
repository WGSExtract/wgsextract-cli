<script lang="ts">
  import ReadDiagnostics from "./ReadDiagnostics.svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { Info } from "@lucide/svelte";
  import { active, fraction, type Job, type JobsApi } from "../../jobs/api.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import TermLink from "../learn/TermLink.svelte";
  import FileRow from "./FileRow.svelte";
  import PersonFilesToolbar from "./PersonFilesToolbar.svelte";
  import { metaText, type LibraryManage } from "./metadata-text.ts";
  import type { MicroarrayStatsRowAction } from "./microarray-stats.ts";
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
    suppressProgressJobId,
    showCoverage,
    microarrayStats,
    manage,
    api,
    onRepairSubmitted,
    refreshLibrary,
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
    suppressProgressJobId?: string;
    showCoverage: (id: string) => void;
    microarrayStats?: MicroarrayStatsRowAction;
    manage?: LibraryManage;
    api?: JobsApi;
    onRepairSubmitted?: (id: string) => void;
    refreshLibrary?: () => void;
  } = $props();
  const selectedIds = new SvelteSet<string>();
  let actionError = $state("");
  const groups = $derived(listedFileGroups(files));
  const progressOwnerByJob = $derived.by(() => {
    const owners = new SvelteMap<string, string>();
    for (const { group, copy } of groups) {
      const file = group.files[0];
      const pending = copy?.status === "being_made" ? copy : file;
      const job = pending.job ? jobs.get(pending.job) : undefined;
      if (job && active(job) && job.id !== suppressProgressJobId && !owners.has(job.id)) {
        owners.set(job.id, file.id);
      }
    }
    return owners;
  });
  const selectableFiles = $derived(files.filter((file) => file.status !== "being_made"));
  $effect(() => {
    const valid = new Set(selectableFiles.map((file) => file.id));
    for (const id of [...selectedIds]) {
      if (!valid.has(id)) selectedIds.delete(id);
    }
  });
  function toggleGroup(groupFiles: GenomeFile[]) {
    const ids = groupFiles.filter((item) => item.status !== "being_made").map((item) => item.id);
    const allIn = ids.length > 0 && ids.every((id) => selectedIds.has(id));
    for (const id of ids) {
      if (allIn) selectedIds.delete(id);
      else selectedIds.add(id);
    }
  }
  function toggleAll() {
    if (selectableFiles.every((file) => selectedIds.has(file.id))) selectedIds.clear();
    else for (const file of selectableFiles) selectedIds.add(file.id);
  }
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

{#if manage && selectableFiles.length}
  <PersonFilesToolbar
    files={selectableFiles}
    {selectedIds}
    {manage}
    onToggleAll={toggleAll}
    onClear={() => selectedIds.clear()}
  />
{/if}
{#if actionError}<p class="library-edit-error" role="alert">{actionError}</p>{/if}
<ReadDiagnostics {person} />
<ul class="sheet sheet-rows source-files" class:with-toolbar={Boolean(manage && selectableFiles.length)}>
  {#each groups as { group, copy } (group.files[0].id)}
    {@const file = group.files[0]}
    {@const pending = copy?.status === "being_made" ? copy : file}
    {@const job = pending.job ? jobs.get(pending.job) : undefined}
    {@const selectable = group.files.filter((item) => item.status !== "being_made")}
    {@const checked = selectable.length > 0 && selectable.every((item) => selectedIds.has(item.id))}
    <li class:source-row-selectable={Boolean(manage && selectable.length)} data-selected={checked || undefined}>
      {#if manage && selectable.length}
        <label class="source-row-check">
          <input
            type="checkbox"
            aria-label={metaText.selectFile(group.name)}
            {checked}
            onchange={() => toggleGroup(selectable)}
          />
        </label>
      {/if}
      <div class="source-row-main">
        <FileRow
          {group}
          {copy}
          {person}
          preferred={preferred?.id === file.id}
          ancestry={file.tag === "RAW" || (mixed && isAlignment(file))}
          {job}
          fraction={fraction(work?.id === job?.id ? work?.progress : job?.progress)}
          showProgress={!job || progressOwnerByJob.get(job.id) === file.id}
          {showCoverage}
          {microarrayStats}
          {openViewer}
          {review}
          {unlist}
          {toggleOrigin}
          {moveFile}
          {manage}
          {api}
          {onRepairSubmitted}
          {refreshLibrary}
          onManageError={(msg: string) => {
            actionError = msg;
          }}
        />
      </div>
    </li>
  {/each}
</ul>
{#if files.some((file) => file.tag === "FASTQ")}
  <p class="reads-note">{readsNote}</p>
{/if}
{#if callsOnly}
  <aside class="notice calls-note">
    <Info size={18} aria-hidden="true" />
    <div>
      <strong>{text.callsSource}</strong>
      <p>{message("next.ui.routes.personSources.a-missing-site-isn-t-the")}</p>
      <p class="source-lesson">
        <TermLink mode="tooltip" term="vcf" /><span class="term-sep" aria-hidden="true">·</span><a
          href={learnHref("variants", "missing")}
        >
          {text.variantSourceHelp}
        </a>
      </p>
    </div>
  </aside>
{/if}

<style>
  .source-files {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .source-files.with-toolbar {
    border-top-left-radius: 0;
    border-top-right-radius: 0;
  }
  .source-files > li {
    transition: background var(--dur-fast) var(--ease);
  }
  .source-files > li:hover {
    background: color-mix(in srgb, var(--c-surface-2) 45%, var(--c-surface));
  }
  .source-files > li[data-selected] {
    background: color-mix(in srgb, var(--c-primary-soft) 38%, var(--c-surface));
  }
  .source-files > li[data-selected]:hover {
    background: color-mix(in srgb, var(--c-primary-soft) 52%, var(--c-surface));
  }
  .source-row-selectable {
    display: flex;
    align-items: stretch;
  }
  .source-row-check {
    display: flex;
    align-items: flex-start;
    padding: calc(var(--sp-3) + 2px) 0 var(--sp-3) var(--sp-4);
    cursor: pointer;
  }
  .source-row-check input {
    inline-size: 16px;
    block-size: 16px;
    margin: 0;
    accent-color: var(--c-primary);
    cursor: pointer;
  }
  .source-row-main {
    flex: 1;
    min-inline-size: 0;
  }
  .source-row-selectable .source-row-main :global(.file-row) {
    padding-inline-start: var(--sp-3);
  }
  @media (max-width: 600px) {
    .source-row-check {
      padding-inline-start: var(--sp-3);
    }
  }
  .reads-note {
    margin: var(--sp-2) 0 0;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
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
    margin-block-start: var(--sp-2);
    color: var(--c-text-2);
  }
</style>
