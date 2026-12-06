<script lang="ts">
  import { ChevronRight, User, Wrench } from "@lucide/svelte";
  import Segmented from "./components/Segmented.svelte";
  import Status from "./components/Status.svelte";
  import YHaplogroup from "./components/YHaplogroup.svelte";
  import { fraction, type Job, type Progress } from "./jobs/api.ts";
  import { activeInputPaths } from "./jobs/rail.ts";
  import { initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { message } from "./locale.ts";
  import type { OpenViewer } from "./routes/access/viewer.ts";
  import FileRow from "./routes/library/FileRow.svelte";
  import JobProgress from "./routes/library/JobProgress.svelte";
  import PersonAction from "./routes/library/PersonAction.svelte";
  import { assignHref, fileIssue, listedFileGroups, personHref } from "./routes/library/model.ts";
  import {
    fileIsRunning,
    filterLibraryFiles,
    filterPersonSummaries,
    resolveJobProgress,
    summarizePerson,
    type LibraryFilter,
    type LibraryView,
  } from "./routes/library/person-summary.ts";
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
    attentionWork,
    activePaths,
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
    attentionWork?: ReadonlyMap<string, Job>;
    activePaths?: ReadonlySet<string>;
    jobProgress: (job: Job) => Progress | undefined;
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    lineage?: (person: Person, line: "y" | "mt") => LineageSummary | undefined;
    quickFix?: QuickFix;
    openViewer?: OpenViewer;
  } = $props();

  const filterId = $props.id();
  let filter = $state<LibraryFilter>("all");
  let query = $state("");
  let view = $state<LibraryView>("people");

  const hasPersonFiles = $derived(people.some((person) => person.files.length > 0));
  const activeView = $derived<LibraryView>(hasPersonFiles ? view : "people");
  const runningPaths = $derived(activePaths ?? activeInputPaths(jobs.values()));
  const summaries = $derived(
    people.map((person) =>
      summarizePerson(person, {
        jobs,
        liveWork,
        attentionWork,
        activePaths: runningPaths,
        jobProgress,
        progress,
        quickFix,
      })
    )
  );
  const attentionCount = $derived(
    summaries.filter((row) => row.needsAttention).length + (unassigned.some(fileIssue) ? 1 : 0)
  );
  const runningCount = $derived(
    summaries.filter((row) => row.running).length +
      (unassigned.some((file) => fileIsRunning(file, jobs, runningPaths)) ? 1 : 0)
  );
  const visiblePeople = $derived(filterPersonSummaries(summaries, filter, query));
  const visibleUnassigned = $derived(
    filterLibraryFiles(unassigned, filter, query, jobs, text.unassigned, runningPaths)
  );
  const visibleFileGroups = $derived.by(() => {
    if (activeView !== "files") return [];
    return summaries.flatMap((summary) => {
      const ownerText = [summary.person.name, summary.person.relationship, summary.person.note]
        .filter(Boolean)
        .join(" ");
      const matching = filterLibraryFiles(summary.person.files, filter, query, jobs, ownerText, runningPaths);
      const keepEmptyPerson = !query.trim() && filter === "all" && summary.person.files.length === 0;
      if (!matching.length && !keepEmptyPerson) return [];
      return [{ summary, files: matching }];
    });
  });
  const firstAssignable = $derived(visibleUnassigned.find((file) => file.selection));
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const hasVisibleResults = $derived(
    (activeView === "people" ? visiblePeople.length > 0 : visibleFileGroups.length > 0) || visibleUnassigned.length > 0
  );
  const viewOptions = $derived<ReadonlyArray<{ value: LibraryView; label: string }>>([
    { value: "people", label: text.people },
    { value: "files", label: message("next.library.summary.allFiles") },
  ]);

  function openPersonRow(event: MouseEvent, id: string) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    const target = event.target;
    if (target instanceof Element && target.closest("a, button, input, select, summary, details, label")) return;
    if (window.getSelection()?.toString()) return;
    location.hash = personHref(id);
  }

  function clearFilters() {
    filter = "all";
    query = "";
  }

  function chooseView(choice: LibraryView) {
    view = choice;
  }
</script>

{#snippet lineageBadges(person: Person)}
  {@const paternal = lineage?.(person, "y")}
  {@const maternal = lineage?.(person, "mt")}
  {#if paternal || maternal}
    <div class="person-lineage">
      {#if paternal?.notice}
        <span>
          {paternal.notice} <a href={paternal.href}>{message("next.ui.shell.genomeTable.view-anyway")}</a>
        </span>
      {:else if paternal?.value}
        <div class="lineage-y">
          {text.paternal}
          <YHaplogroup value={paternal.value} note={paternal.note} metrics={paternal.metrics} mode="compact" />
        </div>
      {/if}
      {#if maternal?.value}
        <span>{text.maternal} <b class="lineage-mt">{maternal.value}</b></span>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet fileRows(files: GenomeFile[], person?: Person)}
  {#each listedFileGroups(files) as { group, copy } (group.files[0].id)}
    {@const pending = copy?.status === "being_made" ? copy : group.files[0]}
    {@const job = pending.job ? jobs.get(pending.job) : undefined}
    {@const liveProgress = job ? resolveJobProgress(job, jobProgress, progress) : undefined}
    <tr class="genome-row">
      <td>
        <FileRow
          {group}
          {copy}
          {person}
          {job}
          fraction={liveProgress?.fraction_scope === "step" ? undefined : fraction(liveProgress)}
          assign={!person && !group.files.some(({ id }) => id === firstAssignable?.id)}
          {openViewer}
          {review}
          {unlist}
        />
      </td>
    </tr>
  {/each}
{/snippet}

{#if people.length || unassigned.length}
  <div class="inventory-toolbar library-toolbar">
    <div class="inventory-controls">
      <div class="inventory-filter">
        <label for={filterId}>{message("next.library.summary.filterStatus")}</label>
        <select id={filterId} bind:value={filter}>
          <option value="all">{message("next.library.summary.filterAll")}</option>
          <option value="attention">
            {message("next.library.summary.filterAttention")}{attentionCount > 0 ? ` (${attentionCount})` : ""}
          </option>
          <option value="running">
            {message("next.library.summary.filterRunning")}{runningCount > 0 ? ` (${runningCount})` : ""}
          </option>
        </select>
      </div>
      <input
        type="search"
        class="inventory-search"
        bind:value={query}
        placeholder={message("next.library.summary.search")}
        aria-label={message("next.library.summary.search")}
      />
    </div>
    {#if hasPersonFiles}
      <Segmented
        label={message("next.library.summary.view")}
        options={viewOptions}
        value={activeView}
        change={chooseView}
      />
    {/if}
  </div>
{/if}

{#if !hasVisibleResults && filtering}
  <div class="sheet sheet-pad library-filter-empty" role="status">
    <p>{message("next.library.summary.noMatches")}</p>
    <button type="button" class="ui-button" data-size="small" onclick={clearFilters}>
      {message("next.library.summary.clearFilters")}
    </button>
  </div>
{:else}
  {#if activeView === "people" && visiblePeople.length}
    <div class="sheet genome-sheet library-people-sheet">
      <table class="data-table library-people-table" aria-label={text.library}>
        <thead>
          <tr>
            <th scope="col">{message("next.library.summary.person")}</th>
            <th scope="col">{text.filesHeading}</th>
            <th scope="col">{text.build}</th>
            <th scope="col" class="num">{message("next.library.summary.coverage")}</th>
            <th scope="col">{text.state}</th>
          </tr>
        </thead>
        <tbody>
          {#each visiblePeople as row (row.person.id)}
            {@const person = row.person}
            <tr class="person-summary-row" onclick={(event) => openPersonRow(event, person.id)}>
              <th scope="row" class="person-cell">
                <div class="person-identity">
                  <!-- TODO(#2212): replace initials span with Avatar component once #2212 merges -->
                  <span class="avatar" aria-hidden="true">{initials(person.name)}</span>
                  <div class="person-meta">
                    <div class="person-title">
                      <a class="person-link" href={personHref(person.id)}>{person.name}</a>
                      {#if person.relationship}<small class="person-role">{person.relationship}</small>{/if}
                    </div>
                    {@render lineageBadges(person)}
                  </div>
                  <ChevronRight size={16} class="person-chevron" aria-hidden="true" />
                </div>
              </th>
              <td class="person-files-cell" data-label={text.filesHeading}>
                {#if row.fileSummary}
                  <span class="file-summary">{row.fileSummary}</span>
                {:else}
                  <span class="summary-empty">{message("next.library.summary.noFiles")}</span>
                {/if}
              </td>
              <td class="person-build-cell" data-label={text.build} data-empty={!row.builds.length || undefined}>
                {#if row.builds.length}
                  {row.builds.join(" · ")}
                {:else}
                  <span class="summary-empty" aria-hidden="true">—</span>
                {/if}
              </td>
              <td
                class="num person-coverage-cell"
                data-label={message("next.library.summary.coverage")}
                data-empty={!row.coverage || undefined}
              >
                {#if row.coverage}
                  {row.coverage}
                {:else}
                  <span class="summary-empty" aria-hidden="true">—</span>
                {/if}
              </td>
              <td class="person-state-cell" data-actions>
                <div class="person-state-stack">
                  {#if row.work}
                    <JobProgress job={row.work} person={person.name} />
                  {/if}
                  {#if row.attentionJob}
                    <div class="person-failed-job">
                      <Status tone="failed">{message("next.library.summary.jobAttention")}</Status>
                      <JobProgress job={row.attentionJob} person={person.name} />
                    </div>
                  {/if}
                  {#if row.fixes.length > 0}
                    <Status tone="needs_fix">{row.statusLabel}</Status>
                  {:else if !row.work && !row.attentionJob && (row.running || person.files.length > 0 || !unlist)}
                    <Status tone={row.statusTone}>{row.statusLabel}</Status>
                  {/if}
                  <div class="person-row-actions">
                    <PersonAction
                      {person}
                      {inventory}
                      {jobs}
                      work={row.work ?? row.attentionJob}
                      {review}
                      {quickFix}
                      canEdit={!!unlist}
                      showWork={false}
                      showDna={false}
                    />
                  </div>
                </div>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if activeView === "files" && visibleFileGroups.length}
    <div class="sheet genome-sheet">
      <table class="data-table" aria-label={text.library}>
        <thead>
          <tr><th scope="col">{text.file}</th></tr>
        </thead>
        {#each visibleFileGroups as { summary, files } (summary.person.id)}
          {@const person = summary.person}
          <tbody>
            <tr class="person-row">
              <th scope="rowgroup">
                <div class="person">
                  <!-- TODO(#2212): replace initials span with Avatar component once #2212 merges -->
                  <span class="avatar" aria-hidden="true">{initials(person.name)}</span>
                  <a href={personHref(person.id)}>{person.name}</a>
                  {#if person.relationship}<small>{person.relationship}</small>{/if}
                  {@render lineageBadges(person)}
                  <div class="person-action">
                    {#if summary.work && summary.attentionJob}
                      <JobProgress job={summary.attentionJob} person={person.name} />
                    {/if}
                    <PersonAction
                      {person}
                      {inventory}
                      {jobs}
                      work={summary.work ?? summary.attentionJob}
                      {review}
                      {quickFix}
                      canEdit={!!unlist}
                    />
                  </div>
                </div>
              </th>
            </tr>
            {@render fileRows(files, person)}
          </tbody>
        {/each}
      </table>
    </div>
  {/if}

  {#if visibleUnassigned.length}
    <section class="unassigned-section" aria-labelledby="library-unassigned-heading">
      <div class="sheet">
        <div class="unassigned-header">
          <div class="person">
            <span class="avatar" aria-hidden="true">?</span>
            <h2 id="library-unassigned-heading">{text.unassigned}</h2>
            <small>{text.unassignedHelp}</small>
          </div>
          {#if unlist && firstAssignable}
            <a class="ui-button" data-size="small" href={assignHref(firstAssignable.id)}>
              <User size={14} aria-hidden="true" />{text.choosePerson}
            </a>
          {:else if visibleUnassigned.some(fileIssue)}
            <button
              class="ui-button"
              data-size="small"
              type="button"
              onclick={() => review(visibleUnassigned.filter(fileIssue))}
            >
              <Wrench size={14} aria-hidden="true" />{text.reviewFix}
            </button>
          {/if}
        </div>
        <ul class="sheet-rows unassigned-list">
          {#each listedFileGroups(visibleUnassigned) as { group, copy } (group.files[0].id)}
            {@const pending = copy?.status === "being_made" ? copy : group.files[0]}
            {@const job = pending.job ? jobs.get(pending.job) : undefined}
            {@const liveProgress = job ? resolveJobProgress(job, jobProgress, progress) : undefined}
            <li>
              <FileRow
                {group}
                {copy}
                {job}
                fraction={liveProgress?.fraction_scope === "step" ? undefined : fraction(liveProgress)}
                assign={!group.files.some(({ id }) => id === firstAssignable?.id)}
                {openViewer}
                {review}
                {unlist}
              />
            </li>
          {/each}
        </ul>
      </div>
    </section>
  {/if}
{/if}
