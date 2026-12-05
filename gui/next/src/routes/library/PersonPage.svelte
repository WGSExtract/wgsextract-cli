<script lang="ts">
  import { message } from "../../locale.ts";
  import { Ellipsis, Plus, Wrench } from "@lucide/svelte";
  import { ancestrySource } from "../../guided/ancestry.ts";
  import { localPath } from "../../guided/operations.ts";
  import { useSavedResults } from "../../guided/saved-results.svelte.ts";
  import type { Job, JobsApi } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import { initials, type GenomeFile, type Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import JobProgress from "./JobProgress.svelte";
  import { addHref, copyIds, derivedFiles, fileIssue, personJob, referenceHref, referenceIssue } from "./model.ts";
  import PersonAncestry from "./PersonAncestry.svelte";
  import PersonResults from "./PersonResults.svelte";
  import PersonSex from "./PersonSex.svelte";
  import PersonSources from "./PersonSources.svelte";
  import PersonTasks from "./PersonTasks.svelte";
  import type { QuickFix } from "./repair-plan.ts";

  let {
    person,
    inventory,
    jobs,
    api,
    unlist,
    review,
    edit,
    installed,
    historyRevision,
    openViewer,
    quickFix,
  }: {
    person: Person;
    inventory: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    api?: JobsApi;
    unlist?: (file: GenomeFile) => void;
    review: (files: GenomeFile[]) => void;
    edit?: () => void;
    openViewer?: OpenViewer;
    installed: boolean;
    historyRevision: string;
    quickFix?: QuickFix;
  } = $props();
  const copies = $derived(copyIds(person.files));
  const outputs = $derived(
    derivedFiles(person, inventory).filter((file) => {
      const job = file.job ? jobs.get(file.job) : undefined;
      return !copies.has(file.id) && file.status === "ready" && (!job || job.status === "succeeded");
    })
  );
  const outputIds = $derived(new Set(outputs.map(({ id }) => id)));
  // Keep alignments and calls available as inputs, even when they are also results.
  const files = $derived(
    person.files
      .filter((file) => !outputIds.has(file.id) || ["BAM", "CRAM", "VCF", "gVCF"].includes(file.tag))
      .sort(
        (left, right) =>
          Number(right.tag === "RAW" && !fileIssue(right)) - Number(left.tag === "RAW" && !fileIssue(left))
      )
  );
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
    ...(kinds.has("BAM") || kinds.has("CRAM") ? [text.alignmentSource] : []),
    ...(kinds.has("VCF") || kinds.has("gVCF") ? [text.callsSource] : []),
    ...(kinds.has("RAW") ? [text.chipSource] : []),
    ...(kinds.has("FASTQ") ? [text.readsSource] : []),
  ]);
  const fixes = $derived(files.filter(fileIssue));
  const reference = $derived(fixes.find((file) => file.ref && referenceIssue(file))?.ref);
  const active = $derived(personJob(person, jobs));
  const realign = $derived(active?.op === "realign" ? active : undefined);
  const realignSource = $derived(realign && files.find((file) => file.active_job === realign.id));
  const alignments = $derived(
    sources.filter(
      (file) =>
        (file.tag === "BAM" || file.tag === "CRAM") &&
        file.person_sources_complete &&
        file.job &&
        jobs.get(file.job)?.op === "realign"
    )
  );
  const alignment = $derived(alignments.length === 1 ? alignments[0] : undefined);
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
      <strong>{realign.status === "running" ? "A new alignment is being made" : "Realign is queued"}</strong>
      <p>
        {realignSource ? `${realignSource.name} remains in the Library. ` : ""}{message(
          "next.ui.routes.personPage.the-new-alignment-will-be-available"
        )}
      </p>
    </div>
    <JobProgress job={realign} />
  </aside>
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
    {#if reference}<a class="ui-button" data-size="small" href={referenceHref(reference)}>{text.references}</a>{/if}
  </aside>
{/if}

<div class="person-body" class:with-tasks={files.length > 0 && !readsOnly}>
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
    <section class="person-section">
      <div class="person-section-head">
        <h2>{text.filesHeading}</h2>
        {#if edit && files.length}<a href={addHref(person.id)}>{text.addFor(person.name)}</a>{/if}
      </div>
      {#if files.length}
        <PersonSources {person} {files} {review} {unlist} {openViewer} preferred={alignment} />
      {:else}
        <div class="sheet sheet-pad person-empty">
          <p>{text.personNoFiles}</p>
          {#if edit}<a class="ui-button" href={addHref(person.id)}>
              <Plus size={16} aria-hidden="true" />{text.add}
            </a>{/if}
        </div>
      {/if}
      {#if realign || alignment}
        <details class="realign-lesson">
          <summary>{message("next.ui.routes.personPage.why-make-a-new-alignment")}</summary>
          <p>
            {message("next.ui.routes.personPage.different-builds-use-different-genome-coordinates")}
            <a href={learnHref("reference")}>{message("next.ui.routes.personPage.learn-about-reference-builds")}</a>
          </p>
          {#if realign}<a href={jobHref(realign.id)}>{message("next.ui.routes.personPage.view-realign-job")}</a>
          {:else if alignment?.job}<a href={jobHref(alignment.job)}>{text.viewResult}</a>{/if}
        </details>
      {/if}
    </section>
    {#if outputs.length || saved.length || (files.length && !readsOnly)}
      <PersonResults {person} {outputs} {jobs} {saved} {api} {openViewer} />
    {/if}
  </div>
  {#if files.length}
    <PersonTasks {person} {inventory} {sources} {jobs} transition={realign} preferred={alignment} />
  {:else}
    <section class="person-section">
      <div class="person-section-head">
        <h2>{message("next.ui.routes.personPage.what-you-can-do")}</h2>
        <a href="#tools">{text.allTools}</a>
      </div>
    </section>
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
</style>
