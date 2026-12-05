<script lang="ts">
  import { User, Wrench } from "@lucide/svelte";
  import YHaplogroup from "./components/YHaplogroup.svelte";
  import type { Job, Progress } from "./jobs/api.ts";
  import { initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { message } from "./locale.ts";
  import type { OpenViewer } from "./routes/access/viewer.ts";
  import FileRow from "./routes/library/FileRow.svelte";
  import PersonAction from "./routes/library/PersonAction.svelte";
  import { assignHref, fileIssue, listedFileGroups, personHref } from "./routes/library/model.ts";
  import type { QuickFix } from "./routes/library/repair-plan.ts";
  import { text } from "./strings.ts";
  import type { LineageSummary } from "./y-result.ts";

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

{#snippet rows(files: GenomeFile[], person?: Person)}
  {#each listedFileGroups(files) as { group, copy } (group.files[0].id)}
    {@const pending = copy?.status === "being_made" ? copy : group.files[0]}
    {@const job = pending.job ? jobs.get(pending.job) : undefined}
    <tr class="genome-row">
      <td>
        <FileRow
          {group}
          {copy}
          {person}
          {job}
          fraction={job ? (progress[job.id]?.fraction ?? jobProgress(job)?.fraction) : undefined}
          assign={!person && !group.files.some(({ id }) => id === firstAssignable?.id)}
          {openViewer}
          {review}
          {unlist}
        />
      </td>
    </tr>
  {/each}
{/snippet}

<div class="sheet genome-sheet">
  <table class="data-table" aria-label={text.library}>
    <thead>
      <tr><th scope="col">{text.file}</th></tr>
    </thead>
    {#each people as person (person.id)}
      {@const work = liveWork.get(person.id)}
      {@const paternal = lineage?.(person, "y")}
      {@const maternal = lineage?.(person, "mt")}
      <tbody>
        <tr class="person-row">
          <th scope="rowgroup">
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
        {@render rows(person.files, person)}
      </tbody>
    {/each}
    {#if unassigned.length}
      <tbody>
        <tr class="person-row">
          <th scope="rowgroup">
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
