<script lang="ts">
  import { message } from "../../locale.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import { Ellipsis, Plus, Wrench } from "@lucide/svelte";
  import { ancestrySource } from "../../guided/ancestry.ts";
  import { localPath } from "../../guided/operations.ts";
  import { useSavedResults } from "../../guided/saved-results.svelte.ts";
  import { active, type Job, type JobsApi } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { initials, type GenomeFile, type Person } from "../../library.ts";
  import { LibraryError, setFileOrigin, type LibraryAction } from "../../library-edit.ts";
  import { text } from "../../strings.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import JobProgress from "./JobProgress.svelte";
  import {
    addHref,
    buildName,
    copyIds,
    derivedFiles,
    fileIssue,
    isAlignment,
    isDfasta,
    isGeneratedFile,
    isVariant,
    toolFileHref,
  } from "./model.ts";
  import PersonAncestry from "./PersonAncestry.svelte";
  import PersonCoverage from "./PersonCoverage.svelte";
  import PersonJobFailure from "./PersonJobFailure.svelte";
  import PersonResults from "./PersonResults.svelte";
  import PersonSex from "./PersonSex.svelte";
  import PersonSources from "./PersonSources.svelte";
  import PersonTasks from "./PersonTasks.svelte";
  import type { QuickFix } from "./repair-plan.ts";

  let {
    person,
    inventory,
    jobs: store,
    work,
    api,
    libraryEdit,
    review,
    installed,
    historyRevision,
    openViewer,
    quickFix,
  }: {
    person: Person;
    inventory: GenomeFile[];
    jobs: JobsStore;
    work?: Job;
    api?: JobsApi;
    libraryEdit?: { version?: string; open: (action: LibraryAction) => void; changed: (feedback: string) => void };
    review: (files: GenomeFile[]) => void;
    openViewer?: OpenViewer;
    installed: boolean;
    historyRevision: string;
    quickFix?: QuickFix;
  } = $props();
  const { remote } = desktopLocation();
  const edit = $derived(libraryEdit ? () => libraryEdit.open({ kind: "person", person }) : undefined);
  const unlist = $derived(
    libraryEdit ? (file: GenomeFile) => libraryEdit.open({ kind: "file", file, listed: false }) : undefined
  );
  const moveFile = $derived(
    libraryEdit ? (file: GenomeFile) => libraryEdit.open({ kind: "move", file, currentPersonId: person.id }) : undefined
  );
  const jobs = $derived(store.jobs);
  const copies = $derived(copyIds(person.files));
  const outputs = $derived(
    derivedFiles(person, inventory).filter((file) => {
      const job = file.job ? jobs.get(file.job) : undefined;
      return !copies.has(file.id) && file.status === "ready" && (!job || job.status === "succeeded");
    })
  );
  const outputIds = $derived(new Set(outputs.map(({ id }) => id)));
  // Keep alignments, calls and dFASTAs available as inputs, even when they are also results.
  const files = $derived(
    person.files
      .filter((file) => !outputIds.has(file.id) || isAlignment(file) || isVariant(file) || isDfasta(file))
      .sort(
        (left, right) =>
          Number(isGeneratedFile(left)) - Number(isGeneratedFile(right)) ||
          Number(right.tag === "RAW" && !fileIssue(right)) - Number(left.tag === "RAW" && !fileIssue(left))
      )
  );
  let hideGenerated = $state(false);
  let originBusy = $state(false);
  let originError = $state("");
  const generatedCount = $derived(files.filter(isGeneratedFile).length);
  const visibleFiles = $derived(hideGenerated ? files.filter((file) => !isGeneratedFile(file)) : files);
  $effect(() => {
    void person.id;
    originError = "";
  });
  async function handleToggleOrigin(file: GenomeFile) {
    if (!libraryEdit?.version || originBusy) return;
    originBusy = true;
    originError = "";
    try {
      await setFileOrigin(
        file.id,
        isGeneratedFile(file) ? "lab" : "generated",
        libraryEdit.version,
        AbortSignal.timeout(10_000)
      );
      libraryEdit.changed(message("next.files.originUpdated"));
    } catch (reason) {
      if (reason instanceof LibraryError && reason.code === "library_changed") {
        originError = text.libraryChanged;
        libraryEdit.changed(text.libraryChanged);
      } else {
        originError = text.libraryEditFailed;
      }
    } finally {
      originBusy = false;
    }
  }
  const savedSources = $derived(
    person.files.filter(
      (file) => file.status === "ready" && file.path && localPath(file.path) && ancestrySource(file.path)
    )
  );
  const sources = $derived(
    files.filter((file) => !file.compressed_copy_id && savedSources.includes(file) && !fileIssue(file))
  );
  const history = useSavedResults(
    () => savedSources.flatMap(({ path }) => (path ? [path] : [])),
    () => historyRevision,
    () => installed
  );
  const lookups = $derived(
    savedSources.flatMap((file) => (file.path ? [{ file, lookup: history.forSource(file.path) }] : []))
  );
  const saved = $derived(
    lookups
      .flatMap(({ file, lookup }) => (lookup.state === "ready" ? lookup.jobs.map((job) => ({ file, job })) : []))
      .sort((a, b) => (b.job.finished ?? "").localeCompare(a.job.finished ?? ""))
  );
  const kinds = $derived(new Set(files.map((file) => file.tag)));
  const sourceTypes = $derived([
    ...(files.some(isAlignment) ? [text.alignmentSource] : []),
    ...(files.some(isVariant) ? [text.callsSource] : []),
    ...(files.some(isDfasta) ? ["dFASTA"] : []),
    ...(kinds.has("RAW") ? [text.chipSource] : []),
    ...(kinds.has("FASTQ") ? [text.readsSource] : []),
  ]);
  const fixes = $derived(files.filter(fileIssue));
  const realign = $derived(work?.op === "reads/realign" && active(work) ? work : undefined);
  const realignSource = $derived(realign && files.find((file) => file.active_job === realign.id));
  const verifiedOutputs = $derived(new Set(derivedFiles(person, person.files).map(({ id }) => id)));
  const alignments = $derived(
    sources.filter(
      (file) =>
        isAlignment(file) &&
        verifiedOutputs.has(file.id) &&
        file.job &&
        jobs.get(file.job)?.op === "reads/realign" &&
        jobs.get(file.job)?.status === "succeeded"
    )
  );
  const alignment = $derived(alignments.length === 1 ? alignments[0] : undefined);
  const coverageFiles = $derived(files.filter((file) => isAlignment(file) && file.status !== "being_made"));
  let coverageSelection = $state<{ person: string; file: string }>();
  let coverageHeading = $state<HTMLHeadingElement>();
  const usableCoverageFiles = $derived(coverageFiles.filter((file) => !fileIssue(file)));
  const coverageFile = $derived(
    (coverageSelection?.person === person.id && coverageFiles.find(({ id }) => id === coverageSelection?.file)) ||
      alignment ||
      usableCoverageFiles.find((file) => file.coverage) ||
      usableCoverageFiles.find((file) => file.depth != null) ||
      usableCoverageFiles[0] ||
      coverageFiles[0]
  );
  function selectCoverage(file: string) {
    coverageSelection = { person: person.id, file };
  }
  function showCoverage(file: string) {
    selectCoverage(file);
    coverageHeading?.focus({ preventScroll: true });
    coverageHeading?.scrollIntoView({ block: "start" });
  }
  const olderAlignments = $derived(
    sources.filter((file) => (file.tag === "BAM" || file.tag === "CRAM") && buildName(file.build) === "GRCh37")
  );
  const realignHelp = $derived(!realign && !alignment && olderAlignments.length > 0);
  const readsOnly = $derived(files.length > 0 && files.every((file) => file.tag === "FASTQ"));
</script>

<header class="person-heading">
  <span class="avatar person-avatar" aria-hidden="true">{initials(person.name)}</span>
  <div class="person-summary">
    <h1>{person.name}</h1>
    <p>{[person.relationship, text.fileCount(files.length), ...sourceTypes].filter(Boolean).join(" · ")}</p>
    {#if person.note}<p>{person.note}</p>{/if}
    <PersonSex {person} editable={Boolean(edit)} />
  </div>
  {#if edit}<button type="button" class="ui-button" data-kind="quiet" aria-label={text.editPerson} onclick={edit}>
      <Ellipsis size={18} aria-hidden="true" />
    </button>{/if}
</header>

{#if realign}
  <aside class="notice person-realign" aria-label={text.realignJob}>
    <div>
      <strong>
        {realign.status === "running" && !realign.cancel_requested
          ? message("next.intake.realignRunning")
          : realign.cancel_requested
            ? message("next.intake.realignStopping")
            : message("next.intake.realignQueued")}
      </strong>
      <p>
        {#if realignSource}{message("next.intake.realignOriginal", { file: realignSource.name })}{/if}
        {#if !realign.cancel_requested}{message("next.ui.routes.personPage.the-new-alignment-will-be-available")}{/if}
      </p>
    </div>
    <JobProgress job={realign} />
  </aside>
{:else if work && !active(work)}
  {#key work.id}<PersonJobFailure job={work} {api} {store} />{/key}
{/if}
{#if fixes.length}
  <aside class="notice library-notice person-notice">
    <Wrench size={19} aria-hidden="true" />
    <div>
      <strong>{text.reviewCount(fixes.length)}</strong>
      <span>
        {fixes.length === 1 ? `${fixes[0].name} · ${fileIssue(fixes[0])}` : text.reviewFixHelp}
        {#if kinds.has("RAW") && sources.some((file) => file.tag === "RAW")}
          {message("next.ui.routes.personPage.the-dna-test-kit-can-still")}{/if}
      </span>
    </div>
    {#if quickFix && !quickFix.busy && quickFix.count(person.id)}
      <button
        class="ui-button"
        type="button"
        data-kind="primary"
        data-size="small"
        onclick={(event) => quickFix?.open(event.currentTarget, person.id)}
      >
        {text.quickFix(quickFix.count(person.id))}
      </button>
    {/if}
    <button class="ui-button" type="button" data-size="small" onclick={() => review(fixes)}>{text.reviewFix}</button>
  </aside>
{/if}

<div class="person-body" class:with-tasks={!remote() && files.length > 0 && !readsOnly}>
  <div class="person-content">
    {#if installed && savedSources.length}
      <PersonAncestry
        {person}
        {sources}
        results={saved}
        loading={lookups.some(({ lookup }) => lookup.state === "checking")}
        unavailable={lookups.some(({ lookup }) => lookup.state === "unavailable")}
        retry={() => history.retry()}
      />
    {/if}
    {#if coverageFile}
      <PersonCoverage
        {person}
        files={coverageFiles}
        file={coverageFile}
        select={selectCoverage}
        bind:heading={coverageHeading}
      />
    {/if}
    <section class="person-section">
      <div class="person-section-head">
        <h2>{text.filesHeading}</h2>
        {#if generatedCount > 0}
          <label class="hide-generated-toggle">
            <input type="checkbox" bind:checked={hideGenerated} />
            <span>{message("next.files.hideGenerated", { count: String(generatedCount) })}</span>
          </label>
        {/if}
        {#if edit && files.length}<a class="ui-button" data-kind="primary" data-size="small" href={addHref(person)}>
            <Plus size={15} aria-hidden="true" />{text.addFor(person.name)}
          </a>{/if}
      </div>
      {#if originError}<p class="library-edit-error" role="alert">{originError}</p>{/if}
      {#if visibleFiles.length}
        <PersonSources
          {person}
          files={visibleFiles}
          {review}
          {unlist}
          toggleOrigin={libraryEdit?.version ? handleToggleOrigin : undefined}
          {moveFile}
          {openViewer}
          {jobs}
          {work}
          {showCoverage}
          preferred={alignment}
        />
      {:else}
        <div class="sheet sheet-pad person-empty">
          <p>{text.personNoFiles}</p>
          {#if edit}<a class="ui-button" href={addHref(person)}>
              <Plus size={16} aria-hidden="true" />{text.add}
            </a>{/if}
        </div>
      {/if}
      {#if realign || alignment || realignHelp}
        <details class="realign-lesson">
          <summary>
            {realignHelp
              ? message("next.intake.whyGRCh38")
              : message("next.ui.routes.personPage.why-make-a-new-alignment")}
          </summary>
          <p>
            {message("next.ui.routes.personPage.different-builds-use-different-genome-coordinates")}
            {realignHelp ? message("next.intake.realignChoice") : message("next.intake.keepOriginal")}
            <a href={learnHref("reference", "liftover")}>
              {message("next.ui.routes.personPage.learn-about-reference-builds")}
            </a>
          </p>
          <div class="realign-links">
            {#if realign}<a class="ui-button" data-size="small" href={jobHref(realign.id)}>
                {message("next.ui.routes.personPage.view-realign-job")}
              </a>
            {:else if alignment?.job}<a class="ui-button" data-size="small" href={jobHref(alignment.job)}>
                {text.viewResult}
              </a>
            {:else if realignHelp}<a
                class="ui-button"
                data-size="small"
                href={toolFileHref("realign", person, olderAlignments)}
              >
                {message("next.intake.planRealign")}
              </a>{/if}
          </div>
        </details>
      {/if}
    </section>
    {#if outputs.length || saved.length || (files.length && !readsOnly)}
      <PersonResults {person} {outputs} {jobs} {saved} {api} {openViewer} />
    {/if}
  </div>
  {#if !remote()}
    {#if files.length}
      <PersonTasks {person} {inventory} {sources} {jobs} transition={realign} preferred={alignment} />
    {:else}
      <section class="person-section">
        <div class="person-section-head">
          <h2>{message("next.ui.routes.personPage.what-you-can-do")}</h2>
          <a class="ui-button" data-size="small" href="/next/tools">{text.allTools}</a>
        </div>
      </section>
    {/if}
  {/if}
</div>

<style>
  .person-heading {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: 14px;
  }
  .person-summary {
    flex: 1;
    min-inline-size: 14ch;
    overflow-wrap: anywhere;
  }
  .person-avatar {
    inline-size: 44px;
    block-size: 44px;
    font-size: 15px;
    margin-block-start: 5px;
  }
  .person-summary p {
    margin: 3px 0 0;
    max-width: 62ch;
  }
  .person-body {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0 32px;
  }
  @container main (min-width: 950px) {
    .person-body.with-tasks {
      grid-template-columns: minmax(0, 1fr) 320px;
    }
  }
  .person-empty {
    min-height: 145px;
    display: grid;
    place-content: center;
    justify-items: center;
    gap: 6px;
  }
  .person-empty p {
    margin: 0;
  }
  .person-notice,
  .person-realign {
    margin-block: var(--section-gap) 0;
  }
  .person-realign {
    color: var(--c-text);
    background: color-mix(in srgb, var(--c-info-soft) 50%, var(--c-surface));
    border-color: color-mix(in srgb, var(--c-info) 38%, var(--c-border));
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
  }
  .person-realign p {
    margin: 2px 0 0;
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .realign-lesson {
    border-top: 1px solid var(--c-border);
    margin-block: 10px 0;
    padding-block-start: 7px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  .realign-lesson summary {
    cursor: pointer;
  }
  .realign-links {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 14px;
  }
  .hide-generated-toggle {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-size: var(--fs-sm, 13px);
    color: var(--c-text-2);
    margin-inline-start: auto;
    cursor: pointer;
  }
</style>
