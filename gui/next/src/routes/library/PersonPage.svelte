<script lang="ts">
  import { ArrowRightLeft, ChevronLeft, ChevronRight, Dna, Ellipsis, Gauge, SlidersHorizontal, Table2, Workflow } from "@lucide/svelte";
  import { SvelteSet } from "svelte/reactivity";
  import GenomeTable from "../../GenomeTable.svelte";
  import type { Job } from "../../jobs/api.ts";
  import { jobHref, time } from "../../jobs/format.ts";
  import { ancestrySource } from "../../guided/ancestry.ts";
  import { conversions } from "../../guided/convert.ts";
  import { localPath } from "../../guided/operations.ts";
  import { useSavedResults } from "../../guided/saved-results.svelte.ts";
  import { initials, type GenomeFile, type JobUpdate, type Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { learnHref } from "../learn/routes.ts";
  import { addHref, canMakeDna, derivedFiles, jobFor } from "./model.ts";
  import PersonAction from "./PersonAction.svelte";
  import PersonAncestry from "./PersonAncestry.svelte";
  import ViewerButton from "../access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../access/viewer.ts";

  let { person, inventory, jobs, progress, unlist, review, edit, installed, historyRevision, openViewer }: {
    person: Person; inventory: GenomeFile[]; jobs: ReadonlyMap<string, Job>; progress: Record<string, JobUpdate>;
    unlist?: (file: GenomeFile) => void; review: (files: GenomeFile[]) => void; edit?: () => void; openViewer?: OpenViewer;
    installed: boolean; historyRevision: string;
  } = $props();
  const sources = $derived(person.files.filter((file) => file.status === "ready" && file.path && localPath(file.path) && ancestrySource(file.path)));
  const history = useSavedResults(() => sources.flatMap(({ path }) => path ? [path] : []), () => historyRevision, () => installed);
  const lookups = $derived(sources.flatMap((file) => file.path ? [{ file, lookup: history.forSource(file.path) }] : []));
  const saved = $derived(lookups.flatMap(({ file, lookup }) => lookup.state === "ready" ? lookup.jobs.map((job) => ({ file, job })) : [])
    .sort((a, b) => (b.job.finished ?? "").localeCompare(a.job.finished ?? "")));
  const savedConversions = $derived(saved.flatMap(({ file, job }) => {
    const format = conversions.find(({ op }) => op === job.op);
    return format ? [{ file, job, format }] : [];
  }));
  const savedPaths = $derived(new SvelteSet(savedConversions.flatMap(({ job }) => (job.result?.outputs ?? []).map(({ path }) => path))));
  const derivedOutputs = $derived(derivedFiles(person, inventory));
  const results = $derived(derivedOutputs.filter((file) => !file.path || !savedPaths.has(file.path)));
  const fileNames = $derived(new Map(person.files.map((file) => [file.id, file.name])));
  const kinds = $derived(new Set(person.files.map((file) => file.tag)));
  const sourceTypes = $derived([
    ...(kinds.has("BAM") || kinds.has("CRAM") ? [text.alignmentSource] : []),
    ...(kinds.has("VCF") || kinds.has("gVCF") ? [text.callsSource] : []),
    ...(kinds.has("RAW") ? [text.chipSource] : []),
    ...(kinds.has("FASTQ") ? [text.readsSource] : []),
  ]);
  const failed = $derived(person.files.flatMap((file) => {
    const job = jobFor(file, jobs);
    return job && (job.status === "failed" || job.status === "interrupted") ? [{ file, job }] : [];
  }));
  const id = $derived(encodeURIComponent(person.id));
  const alignments = $derived(person.files.filter((file) => file.tag === "BAM" || file.tag === "CRAM"));
  const reads = $derived(person.files.filter((file) => file.tag === "FASTQ"));
  function toolHref(slug: string, candidates: GenomeFile[]) {
    const query = new URLSearchParams({ person: person.id });
    if (candidates.length === 1) query.set("file", candidates[0].id);
    return `#tools/${slug}?${query}`;
  }
</script>

<a href="#library" class="back person-back"><ChevronLeft size={15} aria-hidden="true" />{text.backToLibrary}</a>
<header class="person-heading">
  <span class="avatar person-avatar" aria-hidden="true">{initials(person.name)}</span>
  <div class="person-summary">
    <div class="person-name">
      <h1>{person.name}</h1>
      {#if person.relationship}<span>{person.relationship}</span>{/if}
    </div>
    <p>{text.fileCount(person.files.length)}{#if sourceTypes.length} · {sourceTypes.join(" · ")}{/if}</p>
    {#if sourceTypes.length === 1 && sourceTypes[0] === text.callsSource}
      <p><a class="source-help" href={learnHref("variants", "missing")}>{text.variantSourceHelp}</a></p>
    {/if}
    {#if person.folder}<p><code>{person.folder}</code></p>{/if}
    {#if person.note}<p>{person.note}</p>{/if}
  </div>
  <PersonAction {person} {inventory} {jobs} {review} canEdit={!!edit} />
  {#if edit}<button type="button" class="quiet" aria-label={text.editPerson} onclick={edit}><Ellipsis size={18} aria-hidden="true" /></button>{/if}
</header>

<div class="person-body">
<div class="person-content">
{#if installed && sources.length}
  <PersonAncestry {person} {sources} results={saved}
    loading={lookups.some(({ lookup }) => lookup.state === "checking")}
    unavailable={lookups.some(({ lookup }) => lookup.state === "unavailable")} retry={history.retry} />
{/if}
<section class="person-section">
  <div class="section-head">
    <h2>{text.filesHeading}</h2>
    {#if edit && person.files.length}<a href={addHref(person.id)}>{text.addFor(person.name)}</a>{/if}
  </div>
  {#if person.files.length}
    <GenomeTable people={[person]} {inventory} {jobs} {progress} {review} {unlist} {openViewer} sourcesOnly />
  {:else}
    <p class="person-empty">{text.personNoFiles}</p>
  {/if}
</section>
{#if person.files.length}
  <section class="person-section">
    <div class="section-head"><h2>{text.madeFrom}</h2></div>
    {#if results.length || failed.length || savedConversions.length}
      <ul class="derived-list">
        {#each savedConversions as { file, job, format } (job.id)}
          {@const viewerFile = openViewer && derivedOutputs.find((output) => output.job === job.id && output.status !== "being_made"
            && viewerFormat(output.name) && job.result?.outputs?.some(({ path }) => path === output.path))}
          <li>
            <div><strong>{format.label} conversion</strong><small>From {file.name}{job.finished ? ` · ${time(job.finished, true)}` : ""}</small></div>
            <div class="derived-actions">
              {#if openViewer && viewerFile}<ViewerButton entry={libraryViewerEntry(viewerFile, person.name)} open={openViewer} />{/if}
              <a href={jobHref(job.id)}>{text.viewResult}<ChevronRight size={14} aria-hidden="true" /></a>
            </div>
          </li>
        {/each}
        {#each results as file (file.id)}
          <li>
            <div><strong class="filename">{file.name}</strong><small>{text.derivedFrom((file.source_ids ?? []).map((source) => fileNames.get(source)).filter(Boolean).join(", "))}</small></div>
            <div class="derived-actions">
              {#if openViewer && file.status !== "being_made" && viewerFormat(file.name)}
                <ViewerButton entry={libraryViewerEntry(file, person.name)} open={openViewer} />
              {/if}
              {#if file.job}<a href={jobHref(file.job)}>{text.viewResult}<ChevronRight size={14} aria-hidden="true" /></a>{/if}
            </div>
          </li>
        {/each}
        {#each failed as { file, job } (file.id)}
          <li><div><strong class="filename">{file.name}</strong><small>{text.jobDidNotFinish}</small></div><a href={jobHref(job.id)}>{text.jobs}<ChevronRight size={14} aria-hidden="true" /></a></li>
        {/each}
      </ul>
    {:else}<p class="person-empty">{text.noResults}</p>{/if}
  </section>
{/if}
</div>
{#if person.files.length}
  <aside class="person-section">
    <div class="section-head"><h2>{text.doWithGenome}</h2></div>
    <div class="person-options">
      {#if person.files.some(canMakeDna)}
        <a href={`#dna-test/${id}`}><Table2 size={16} aria-hidden="true" />{text.dnaTest}<ChevronRight size={14} aria-hidden="true" /></a>
      {/if}
      {#if alignments.length}
        <a href={`#convert/${id}`}><ArrowRightLeft size={16} aria-hidden="true" />{text.convert}<ChevronRight size={14} aria-hidden="true" /></a>
        <a href={toolHref("coverage-sample", alignments)}><Gauge size={16} aria-hidden="true" />{text.estimateDepth}<ChevronRight size={14} aria-hidden="true" /></a>
      {/if}
      {#if reads.length}
        <a href={toolHref("align", reads)}><Workflow size={16} aria-hidden="true" />{text.alignJob}<ChevronRight size={14} aria-hidden="true" /></a>
      {/if}
      {#if sources.length}
        <a href={`#ancestry/${id}`}><Dna size={16} aria-hidden="true" />{text.ancestry}<ChevronRight size={14} aria-hidden="true" /></a>
      {/if}
      <a href="#tools"><SlidersHorizontal size={16} aria-hidden="true" />{text.allTools}<ChevronRight size={14} aria-hidden="true" /></a>
    </div>
  </aside>
{/if}
</div>

<style>
  .person-back, .derived-list a { display: inline-flex; gap: 5px; align-items: center; }
  .person-heading { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; padding-block: 8px 20px; border-bottom: 1px solid var(--c-border); }
  .person-summary { flex: 1; min-inline-size: 14ch; overflow-wrap: anywhere; }
  .person-name { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
  .person-name span { color: var(--c-text-3); }
  .person-avatar { inline-size: 44px; block-size: 44px; font-size: 15px; }
  .person-summary p { margin: 3px 0 0; }
  .person-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 0 20px; }
  @media (min-width: 1220px) {
    .person-body:has(aside) { grid-template-columns: minmax(0, 1fr) 236px; }
  }
  .person-section { margin-block-start: 24px; }
  .section-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 8px; margin-block-end: 8px; }
  h2 { margin: 0; font-size: 16px; }
  .section-head a, .derived-list a, .source-help { color: var(--c-primary); font-size: 13px; }
  .person-empty, .derived-list { border: 1px solid var(--c-border); border-radius: var(--v2-r-lg); margin: 0; max-width: none; }
  .person-empty { padding: 15px; }
  .derived-list { list-style: none; padding: 0; background: var(--c-surface); }
  .derived-list li { display: flex; align-items: center; gap: 10px; justify-content: space-between; padding: 10px 14px; }
  .derived-list li + li { border-top: 1px solid var(--c-border); }
  .derived-list small { display: block; color: var(--c-text-3); }
  .derived-actions { display: flex; flex-wrap: wrap; justify-content: end; gap: 6px; }
  .person-options { background: var(--c-surface); border: 1px solid var(--c-border); border-radius: var(--v2-r-lg); }
  .person-options a { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 8px; padding: 10px 12px; text-decoration: none; font-size: 13px; font-weight: 600; }
  .person-options a + a { border-top: 1px solid var(--c-border); }
  .person-options a:hover { background: var(--c-surface-2); border-radius: var(--v2-r); }
</style>
