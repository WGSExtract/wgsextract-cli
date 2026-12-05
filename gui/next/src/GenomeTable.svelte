<script lang="ts">
  import { message } from "./locale.ts";
  import YHaplogroup from "./components/YHaplogroup.svelte";
  import type { LineageSummary } from "./y-result.ts";
  import { User, Wrench } from "@lucide/svelte";
  import { active, type Job, type Progress } from "./jobs/api.ts";
  import Status from "./components/Status.svelte";
  import { bytes, percent } from "./jobs/format.ts";
  import { initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import TermLink from "./routes/learn/TermLink.svelte";
  import PersonAction from "./routes/library/PersonAction.svelte";
  import FileActions from "./routes/library/FileActions.svelte";
  import CompressedCopy from "./routes/library/CompressedCopy.svelte";
  import type { OpenViewer } from "./routes/access/viewer.ts";
  import {
    assignHref,
    buildReference,
    copyIds,
    fileDepth,
    fileIssue,
    genomeGroups,
    personHref,
    referenceHref,
    referenceIssue,
  } from "./routes/library/model.ts";
  import { text } from "./strings.ts";
  import { referenceText } from "./references/strings.ts";
  import type { QuickFix } from "./routes/library/repair-plan.ts";

  let {
    people,
    unassigned = [],
    inventory,
    progress,
    jobs,
    liveWork,
    jobProgress,
    review,
    unlist,
    lineage,
    quickFix,
    openViewer,
  }: {
    people: Person[];
    unassigned?: GenomeFile[];
    inventory: GenomeFile[];
    progress: Record<string, JobUpdate>;
    jobs: ReadonlyMap<string, Job>;
    liveWork: ReadonlyMap<string, Job>;
    jobProgress: (job: Job) => Progress | undefined;
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    lineage?: (person: Person, line: "y" | "mt") => LineageSummary | undefined;
    quickFix?: QuickFix;
    openViewer?: OpenViewer;
  } = $props();
  const firstAssignable = $derived(unassigned.find((file) => file.selection));
</script>

{#snippet rows(files: GenomeFile[], person?: string)}
  {@const copies = copyIds(files)}
  {#each genomeGroups(files.filter((file) => !copies.has(file.id))) as group (group.files[0].id)}
    {@const file = group.files[0]}
    {@const copy = file.compressed_copy_id ? files.find(({ id }) => id === file.compressed_copy_id) : undefined}
    {@const paired = group.files.length > 1}
    {@const assignable = group.files.find((entry) => entry.selection)}
    {@const fraction = file.job ? progress[file.job]?.fraction : undefined}
    {@const issue = fileIssue(file)}
    {@const reference = referenceIssue(file)}
    {@const pending = file.status === "being_made"}
    {@const job = file.job ? jobs.get(file.job) : undefined}
    {@const building = pending && job && active(job)}
    {@const fastq = file.tag === "FASTQ"}
    {@const unverified = ["BAM", "CRAM"].includes(file.tag) && file.readiness?.coordinate_sorted === undefined}
    <tr class="genome-row">
      <td class="file">
        <div class="genome-file">
          <span class="tag genome-tag">
            {#if file.tag === "CRAM"}<TermLink term="cram" />{:else}{file.tag === "RAW" ? "KIT" : file.tag}{/if}
          </span>
          <span class="filename" title={group.name}>{group.name}</span>
        </div>
      </td>
      <td>
        {[file.kit, buildReference(file)].filter(Boolean).join(" · ") ||
          (fastq ? text.notAligned : file.tag === "CRAM" ? text.referenceUnknown : "—")}
        {#if reference}<span class="tag genome-tag ref-tag">{reference}</span>{/if}
      </td>
      <td class="num">
        {#if fileDepth(file) !== undefined}{fileDepth(file)}
        {:else if file.tag === "BAM" || file.tag === "CRAM"}
          <span title={message("next.coverage.libraryUnknown")}>
            <span aria-hidden="true">—</span>
            <span class="visually-hidden">{message("next.coverage.libraryUnknown")}</span>
          </span>
        {:else}—{/if}
      </td>
      <td class="num">
        {paired && group.files.every((mate) => mate.size_gb === file.size_gb)
          ? `2 × ${bytes(file.size_gb * 1e9)}`
          : bytes(group.files.reduce((sum, mate) => sum + mate.size_gb, 0) * 1e9)}
      </td>
      <td class="state-cell">
        <div class="genome-state">
          {#if copy}<CompressedCopy {copy} open={openViewer} {person} />
            {#if fileIssue(copy)}<Status tone="needs_fix">{fileIssue(copy)}</Status>{/if}
          {:else}<Status
              tone={building ? "being_made" : issue ? "needs_fix" : fastq || unverified ? "neutral" : "ready"}
            >
              {building
                ? `${text.beingMade}${fraction === undefined ? "" : ` · ${percent(fraction)}`}`
                : (issue ?? (pending || unverified ? text.checkBeforeUse : fastq ? text.needsAligning : text.ready))}
            </Status>{/if}
          {#if unlist}
            <FileActions
              files={copy ? [...group.files, copy] : group.files}
              label={group.name}
              assign={!person && !paired}
              {review}
              {unlist}
            />
          {/if}
        </div>
        {#if building}<progress aria-label={text.progress(file.name)} max="1" value={fraction}></progress>{/if}
        {#if reference && file.ref}
          <a href={referenceHref(file.ref)}>{referenceText.manage}</a>
        {/if}
        {#if paired && unlist && !person && assignable && firstAssignable?.id !== assignable.id}
          <a href={assignHref(assignable.id)}>{text.choosePerson}</a>
        {/if}
      </td>
    </tr>
  {/each}
{/snippet}

<!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll on narrow screens.) -->
<div class="sheet table-scroll genome-sheet" tabindex="0" role="region" aria-label={text.library}>
  <table class="data-table">
    <thead>
      <tr>
        <th scope="col" class="genome-file-title">{text.file}</th>
        <th scope="col" class="build-col">{text.build} · <TermLink term="reference">{text.referenceTerm}</TermLink></th>
        <th scope="col" class="num">{text.depth}</th><th scope="col" class="num">{text.size}</th><th scope="col">
          {text.state}
        </th>
      </tr>
    </thead>
    {#each people as person (person.id)}
      {@const work = liveWork.get(person.id)}
      {@const paternal = lineage?.(person, "y")}
      {@const maternal = lineage?.(person, "mt")}
      <tbody>
        <tr class="person-row">
          <th colspan="5" scope="rowgroup">
            <div class="person">
              <span class="avatar" aria-hidden="true">{initials(person.name)}</span>
              <a href={personHref(person.id)}>{person.name}</a>
              {#if person.relationship}<small>{person.relationship}</small>{/if}
              {#if paternal || maternal}
                <div class="person-lineage">
                  {#if paternal?.notice}<span>
                      {paternal.notice} <a href={paternal.href}>{message("next.ui.shell.genomeTable.view-anyway")}</a>
                    </span>
                  {:else if paternal?.value}<div class="lineage-y">
                      {text.paternal}
                      <YHaplogroup
                        value={paternal.value}
                        note={paternal.note}
                        metrics={paternal.metrics}
                        mode="compact"
                      />
                    </div>{/if}
                  {#if maternal?.value}<span>{text.maternal} <b class="lineage-mt">{maternal.value}</b></span>{/if}
                </div>
              {/if}
              <div class="person-action">
                <PersonAction
                  {person}
                  {inventory}
                  {jobs}
                  work={work && { ...work, progress: jobProgress(work) }}
                  {review}
                  {quickFix}
                  canEdit={!!unlist}
                />
              </div>
            </div>
          </th>
        </tr>
        {@render rows(person.files, person.name)}
      </tbody>
    {/each}
    {#if unassigned.length}
      <tbody>
        <tr class="person-row">
          <th colspan="5" scope="rowgroup">
            <div class="person">
              <span class="avatar" aria-hidden="true">?</span>{text.unassigned}<small>{text.unassignedHelp}</small>
              {#if unlist && firstAssignable}
                <div class="person-action">
                  <a class="ui-button" data-size="small" href={assignHref(firstAssignable.id)}>
                    <User size={14} aria-hidden="true" />{text.choosePerson}
                  </a>
                </div>
              {:else if unassigned.some(fileIssue)}
                <div class="person-action">
                  <button
                    class="ui-button"
                    data-size="small"
                    type="button"
                    onclick={() => review(unassigned.filter(fileIssue))}
                  >
                    <Wrench size={14} aria-hidden="true" />{text.reviewFix}
                  </button>
                </div>
              {/if}
            </div>
          </th>
        </tr>
        {@render rows(unassigned)}
      </tbody>
    {/if}
  </table>
</div>
