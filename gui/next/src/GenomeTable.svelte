<script lang="ts">
  import { Ellipsis, User, Wrench } from "@lucide/svelte";
  import type { Job } from "./jobs/api.ts";
  import Status from "./components/Status.svelte";
  import { bytes, percent } from "./jobs/format.ts";
  import { initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import TermLink from "./routes/learn/TermLink.svelte";
  import PersonAction from "./routes/library/PersonAction.svelte";
  import ViewerButton from "./routes/access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "./routes/access/viewer.ts";
  import { assignHref, buildName, fileIssue, personHref, referenceHref, referenceIssue } from "./routes/library/model.ts";
  import { text } from "./strings.ts";
  import { referenceText } from "./references/strings.ts";

  let { people, unassigned = [], inventory, progress, jobs, review, unlist, sourcesOnly = false, openViewer }:
    { people: Person[]; unassigned?: GenomeFile[]; inventory: GenomeFile[];
      progress: Record<string, JobUpdate>; jobs: ReadonlyMap<string, Job>;
      review: (files: GenomeFile[]) => void; unlist?: (file: GenomeFile) => void; sourcesOnly?: boolean; openViewer?: OpenViewer } = $props();
  const firstAssignable = $derived(unassigned.find((file) => file.selection));
  const columns = $derived(5 + Number(!!unlist) + Number(!!openViewer));
</script>

{#snippet rows(files: GenomeFile[], person?: string)}
  {#each files as file (file.id)}
    {@const fraction = file.job ? progress[file.job]?.fraction : undefined}
    {@const issue = fileIssue(file)}
    {@const reference = referenceIssue(file)}
    {@const building = file.status === "being_made"}
    {@const fastq = file.tag === "FASTQ"}
    {@const unverified = ["BAM", "CRAM"].includes(file.tag) && file.readiness?.coordinate_sorted === undefined}
    <tr class="genome-row">
      <td class="file">
        <div class="genome-file">
          <span class="tag genome-tag">{#if file.tag === "CRAM"}<TermLink term="cram" />{:else}{file.tag === "RAW" ? "KIT" : file.tag}{/if}</span>
          <div class="genome-name">
            <span class="filename" title={file.name}>{file.name}</span>
            {#if sourcesOnly && file.folder}<small>{text.inFolder(file.folder)}</small>{/if}
          </div>
        </div>
      </td>
      <td>
        {[buildName(file.build), file.ref].filter(Boolean).join(" · ") || (fastq ? text.notAligned : "—")}
        {#if reference}<span class="tag genome-tag ref-tag">{reference}</span>{/if}
      </td>
      <td class="num">{file.depth != null ? `${file.depth_estimated ? "≈ " : ""}${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(file.depth)}×` : "—"}</td>
      <td class="num">{bytes(file.size_gb * 1e9)}</td>
      <td class="state-cell">
        <Status tone={building ? "being_made" : issue ? "needs_fix" : fastq || unverified ? "neutral" : "ready"}>
          {building ? `${text.beingMade}${fraction === undefined ? "" : ` · ${percent(fraction)}`}` : issue ?? (fastq ? text.needsAligning : unverified ? text.checkBeforeUse : text.ready)}
        </Status>
        {#if building}<progress aria-label={text.progress(file.name)} max="1" value={fraction}></progress>{/if}
        {#if reference && file.ref}
          <a href={referenceHref(file.ref)}>{referenceText.manage}</a>
        {/if}
      </td>
      {#if openViewer}
        <td>{#if !building && viewerFormat(file.name)}<ViewerButton entry={libraryViewerEntry(file, person)} open={openViewer} />{/if}</td>
      {/if}
      {#if unlist}
        <td class="overflow-cell">
          <details class="file-overflow">
            <summary aria-label={text.fileActions(file.name)}><Ellipsis size={15} aria-hidden="true" /></summary>
            {#if issue}<button type="button" class="quiet" onclick={() => review([file])}>{text.reviewFix}</button>{/if}
            {#if file.selection}<a href={assignHref(file.id)} class="quiet">{text.choosePerson}</a>{/if}
            <button type="button" class="quiet" aria-label={text.unlistNamed(file.name, file.location)} onclick={(event) => {
              const details = event.currentTarget.closest("details");
              details?.querySelector("summary")?.focus();
              if (details) details.open = false;
              unlist?.(file);
            }}>{text.unlistFileFlow}</button>
          </details>
        </td>
      {/if}
    </tr>
  {/each}
{/snippet}

<!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll on narrow screens.) -->
<div class="sheet table-scroll genome-sheet" data-compact={sourcesOnly || undefined}
  tabindex="0" role="region" aria-label={sourcesOnly ? text.filesHeading : text.library}>
  <table class="data-table">
    <thead><tr>
      <th scope="col" class="genome-file-title">{text.file}</th>
      <th scope="col" class="build-col">{text.build} · <TermLink term="reference">{text.referenceTerm}</TermLink></th>
      <th scope="col" class="num">{text.depth}</th><th scope="col" class="num">{text.size}</th><th scope="col">{text.state}</th>
      {#if openViewer}<th scope="col" class="view-col"><span class="visually-hidden">{text.actions}</span></th>{/if}
      {#if unlist}<th scope="col" class="action-col"><span class="visually-hidden">{text.actions}</span></th>{/if}
    </tr></thead>
    {#each people as person (person.id)}
      <tbody>
        {#if !sourcesOnly}
          <tr class="person-row"><th colspan={columns} scope="rowgroup">
            <div class="person">
              <span class="avatar" aria-hidden="true">{initials(person.name)}</span>
              <a href={personHref(person.id)}>{person.name}</a>
              {#if person.relationship}<small>{person.relationship}</small>{/if}
              <div class="person-action"><PersonAction {person} {inventory} {jobs} {review} canEdit={!!unlist} /></div>
            </div>
          </th></tr>
        {/if}
        {@render rows(person.files, person.name)}
      </tbody>
    {/each}
    {#if unassigned.length}
      <tbody>
        <tr class="person-row"><th colspan={columns} scope="rowgroup">
          <div class="person">
            <span class="avatar" aria-hidden="true">?</span>{text.unassigned}<small>{text.unassignedHelp}</small>
            {#if unlist && firstAssignable}
              <div class="person-action"><a class="quiet next-action" href={assignHref(firstAssignable.id)}><User size={14} aria-hidden="true" />{text.choosePerson}</a></div>
            {:else if unassigned.some(fileIssue)}
              <div class="person-action"><button class="quiet next-action" type="button" onclick={() => review(unassigned.filter(fileIssue))}><Wrench size={14} aria-hidden="true" />{text.reviewFix}</button></div>
            {/if}
          </div>
        </th></tr>
        {@render rows(unassigned)}
      </tbody>
    {/if}
  </table>
</div>
