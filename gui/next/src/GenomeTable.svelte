<script lang="ts">
  import ReadDiagnostics from "./routes/library/ReadDiagnostics.svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { ChevronRight, UserPlus, Wrench } from "@lucide/svelte";
  import Avatar from "./components/Avatar.svelte";
  import WgseIcon from "./icons/WgseIcon.svelte";
  import Segmented from "./components/Segmented.svelte";
  import SortableHeader from "./components/SortableHeader.svelte";
  import Status from "./components/Status.svelte";
  import TableControls from "./components/TableControls.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "./components/table-sort.ts";
  import YHaplogroup from "./components/YHaplogroup.svelte";
  import { active, fraction, type Job, type JobsApi, type Progress } from "./jobs/api.ts";
  import { activeInputPaths } from "./jobs/rail.ts";
  import type { GenomeFile, JobUpdate, Person } from "./library.ts";
  import { activeLocale, message, plural } from "./locale.ts";
  import type { OpenViewer } from "./routes/access/viewer.ts";
  import FileRow from "./routes/library/FileRow.svelte";
  import JobProgress from "./routes/library/JobProgress.svelte";
  import type { MicroarrayStatsRowAction } from "./routes/library/microarray-stats.ts";
  import PersonAction from "./routes/library/PersonAction.svelte";
  import StorageBreakdown from "./routes/library/StorageBreakdown.svelte";
  import { assignHref, fileIssue, listedFileGroups, personHref } from "./routes/library/model.ts";
  import { navigate } from "./router.ts";
  import {
    fileIsRunning,
    filterLibraryFileGroups,
    filterLibraryFiles,
    filterPersonSummaries,
    resolveJobProgress,
    sortPersonSummaries,
    summarizePerson,
    type LibraryFilter,
    type LibraryView,
    type PersonSortColumn,
  } from "./routes/library/person-summary.ts";
  import type { QuickFix } from "./routes/library/repair-plan.ts";
  import { text } from "./strings.ts";
  import { multiPersonActions } from "./tasks/multi-person.ts";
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
    microarrayStats,
    openViewer,
    disconnected,
    api,
    onRepairSubmitted,
    refreshLibrary,
    createPerson,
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
    microarrayStats?: MicroarrayStatsRowAction;
    openViewer?: OpenViewer;
    disconnected?: boolean;
    api?: JobsApi;
    onRepairSubmitted?: (id: string) => void;
    refreshLibrary?: () => void;
    createPerson?: () => void;
  } = $props();

  const filterId = $props.id();
  let filter = $state<LibraryFilter>("all");
  let query = $state("");
  let view = $state<LibraryView>("people");
  let sort = $state<TableSort<PersonSortColumn> | null>(null);
  const selectedIds = new SvelteSet<string>();

  const multiSelectable = $derived(people.length >= 2);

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
  const sortedPeople = $derived(sortPersonSummaries(visiblePeople, sort, activeLocale()));
  const visibleUnassigned = $derived(
    filterLibraryFiles(unassigned, filter, query, jobs, text.unassigned, runningPaths)
  );
  const visibleFileGroups = $derived(
    activeView === "files" ? filterLibraryFileGroups(summaries, filter, query, jobs, runningPaths) : []
  );
  const displayedPeople = $derived(
    activeView === "people"
      ? sortedPeople.map((row) => row.person)
      : visibleFileGroups.map(({ summary }) => summary.person)
  );
  const selectedPeople = $derived.by(() => {
    if (!multiSelectable) return [];
    const byId = new SvelteMap<string, Person>();
    for (const person of displayedPeople) byId.set(person.id, person);
    const ordered: Person[] = [];
    for (const id of selectedIds) {
      const person = byId.get(id);
      if (person) ordered.push(person);
    }
    return ordered;
  });
  const multiActions = $derived(multiPersonActions(selectedPeople));

  $effect(() => {
    if (!multiSelectable) {
      if (selectedIds.size) selectedIds.clear();
      return;
    }
    const visibleIds = new SvelteSet(displayedPeople.map((person) => person.id));
    for (const id of [...selectedIds]) {
      if (!visibleIds.has(id)) selectedIds.delete(id);
    }
  });
  const progressOwners = $derived.by(() => {
    const peopleOwners = new SvelteMap<string, string>();
    const fileOwners = new SvelteMap<string, string>();
    const claimedJobs = new SvelteSet<string>();
    if (activeView === "people") {
      for (const row of sortedPeople) {
        if (row.work && !claimedJobs.has(row.work.id)) {
          claimedJobs.add(row.work.id);
          peopleOwners.set(row.work.id, row.person.id);
        }
      }
    } else {
      for (const { summary } of visibleFileGroups) {
        if (summary.work && !claimedJobs.has(summary.work.id)) {
          claimedJobs.add(summary.work.id);
          peopleOwners.set(summary.work.id, summary.person.id);
        }
      }
      for (const { files } of visibleFileGroups) {
        for (const { group, copy } of listedFileGroups(files)) {
          const pending = copy?.status === "being_made" ? copy : group.files[0];
          const job = pending.job ? jobs.get(pending.job) : undefined;
          if (job && active(job) && !claimedJobs.has(job.id)) {
            claimedJobs.add(job.id);
            fileOwners.set(job.id, group.files[0].id);
          }
        }
      }
    }
    for (const { group, copy } of listedFileGroups(visibleUnassigned)) {
      const pending = copy?.status === "being_made" ? copy : group.files[0];
      const job = pending.job ? jobs.get(pending.job) : undefined;
      if (job && active(job) && !claimedJobs.has(job.id)) {
        claimedJobs.add(job.id);
        fileOwners.set(job.id, group.files[0].id);
      }
    }
    return { people: peopleOwners, files: fileOwners };
  });
  const fileMicroarrayStats = $derived.by((): MicroarrayStatsRowAction | undefined =>
    microarrayStats
      ? {
          ...microarrayStats,
          showProgressFor: (targetFile: GenomeFile, runningJob?: Job) =>
            !runningJob ||
            (!progressOwners.people.has(runningJob.id) &&
              (!progressOwners.files.has(runningJob.id) || progressOwners.files.get(runningJob.id) === targetFile.id)),
        }
      : undefined
  );
  const firstAssignable = $derived(visibleUnassigned.find((file) => file.selection));
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const hasVisibleResults = $derived(
    (activeView === "people" ? sortedPeople.length > 0 : visibleFileGroups.length > 0) || visibleUnassigned.length > 0
  );
  const rowCount = (files: GenomeFile[]) => listedFileGroups(files).length;
  const totalCount = $derived(
    (activeView === "people"
      ? summaries.length
      : summaries.reduce((sum, row) => sum + Math.max(rowCount(row.person.files), 1), 0)) + rowCount(unassigned)
  );
  const shownCount = $derived(
    (activeView === "people"
      ? sortedPeople.length
      : visibleFileGroups.reduce((sum, group) => sum + Math.max(rowCount(group.files), 1), 0)) +
      rowCount(visibleUnassigned)
  );
  const sortColumns = $derived<ReadonlyArray<SortOption<PersonSortColumn>>>([
    { id: "person", label: message("next.library.summary.person") },
    { id: "files", label: text.filesHeading },
    { id: "build", label: text.build },
    { id: "coverage", label: message("next.library.summary.coverage") },
    { id: "state", label: text.state },
  ]);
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
    navigate(personHref(id));
  }

  function clearFilters() {
    filter = "all";
    query = "";
  }

  function chooseView(choice: LibraryView) {
    view = choice;
  }

  function toggleSort(column: PersonSortColumn) {
    sort = nextTableSort(sort, column);
  }

  function setSort(next: TableSort<PersonSortColumn> | null) {
    sort = next;
  }

  function togglePerson(id: string) {
    if (selectedIds.has(id)) selectedIds.delete(id);
    else selectedIds.add(id);
  }

  function clearSelection() {
    selectedIds.clear();
  }
</script>

{#snippet lineageBadges(person: Person)}
  {@const paternal = lineage?.(person, "y")}
  {@const maternal = lineage?.(person, "mt")}
  {#if paternal || maternal}
    <div class="person-lineage">
      {#if paternal?.value}
        <div class="lineage-y">
          {text.paternal}
          <YHaplogroup value={paternal.value} note={paternal.note} metrics={paternal.metrics} mode="compact" />
          {#if paternal.notice}
            <small>
              {paternal.notice}
              {#if paternal.href}<a href={paternal.href}>{text.viewResult}</a>{/if}
            </small>
          {/if}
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
          showProgress={!job || progressOwners.files.get(job.id) === group.files[0].id}
          assign={!person && !group.files.some(({ id }) => id === firstAssignable?.id)}
          microarrayStats={fileMicroarrayStats}
          {openViewer}
          {review}
          {unlist}
          {api}
          {onRepairSubmitted}
          {refreshLibrary}
        />
      </td>
    </tr>
  {/each}
{/snippet}

{#if people.length || unassigned.length}
  <TableControls
    toolbarClass="library-toolbar"
    bind:query
    searchLabel={message("next.library.summary.search")}
    sort={activeView === "people" ? sort : null}
    sortColumns={activeView === "people" ? sortColumns : []}
    onSortChange={activeView === "people" ? setSort : undefined}
    total={totalCount}
    shown={shownCount}
    {filtering}
    noMatchesMessage={message("next.library.summary.noMatches")}
    onClearFilters={clearFilters}
  >
    {#snippet filters()}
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
    {/snippet}
    {#snippet trailing()}
      {#if hasPersonFiles}
        <Segmented
          label={message("next.library.summary.view")}
          options={viewOptions}
          value={activeView}
          change={chooseView}
        />
      {/if}
      {#if createPerson}
        <button type="button" class="ui-button" data-size="small" onclick={createPerson}>
          <UserPlus size={16} aria-hidden="true" />{message("next.library.personCreate.action")}
        </button>
      {/if}
    {/snippet}
  </TableControls>
{/if}

<StorageBreakdown files={inventory} />

{#if selectedPeople.length > 0}
  <section class="sheet library-selection-bar" aria-label={message("next.library.multiSelect.barLabel")}>
    <div class="library-selection-summary">
      <strong role="status">
        {plural(
          {
            one: "next.library.multiSelect.selectedCount.one",
            other: "next.library.multiSelect.selectedCount.other",
          },
          selectedPeople.length
        )}
      </strong>
      {#if selectedPeople.length === 1}
        <span class="library-selection-hint">{message("next.library.multiSelect.selectOneMore")}</span>
      {:else if !multiActions.length}
        <span class="library-selection-hint">{message("next.library.multiSelect.noTasksFit")}</span>
      {/if}
    </div>
    <div class="library-selection-actions">
      {#each multiActions as action, index (action.key)}
        <a class="ui-button" data-size="small" data-kind={index === 0 ? "primary" : undefined} href={action.href}>
          {action.label}
        </a>
      {/each}
      <button type="button" class="ui-button" data-kind="quiet" data-size="small" onclick={clearSelection}>
        {message("next.library.multiSelect.clear")}
      </button>
    </div>
  </section>
{/if}

{#if hasVisibleResults || !filtering}
  {#if activeView === "people" && sortedPeople.length}
    <div class="sheet table-scroll genome-sheet library-people-sheet">
      <table class="data-table library-people-table" aria-label={text.library}>
        <thead>
          <tr>
            <SortableHeader column="person" label={message("next.library.summary.person")} {sort} onSort={toggleSort} />
            <SortableHeader column="files" label={text.filesHeading} {sort} onSort={toggleSort} />
            <SortableHeader column="build" label={text.build} {sort} onSort={toggleSort} />
            <SortableHeader
              column="coverage"
              label={message("next.library.summary.coverage")}
              align="end"
              {sort}
              onSort={toggleSort}
            />
            <SortableHeader column="state" label={text.state} {sort} onSort={toggleSort} />
          </tr>
        </thead>
        <tbody>
          {#each sortedPeople as row (row.person.id)}
            {@const person = row.person}
            <tr
              class="person-summary-row"
              data-selected={selectedIds.has(person.id) || undefined}
              onclick={(event) => openPersonRow(event, person.id)}
            >
              <th scope="row" class="person-cell">
                <div class="person-identity">
                  {#if multiSelectable}
                    <label class="person-select">
                      <input
                        type="checkbox"
                        checked={selectedIds.has(person.id)}
                        aria-label={message("next.library.multiSelect.selectPerson", { name: person.name })}
                        onchange={() => togglePerson(person.id)}
                      />
                    </label>
                  {/if}
                  <Avatar {person} />
                  <div class="person-meta">
                    <div class="person-title">
                      <a class="person-link" href={personHref(person)}>{person.name}</a>
                      {#if person.relationship}<small class="person-role">{person.relationship}</small>{/if}
                    </div>
                    {@render lineageBadges(person)}
                    <ReadDiagnostics {person} />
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
                    <JobProgress
                      job={row.work}
                      person={person.name}
                      showProgress={progressOwners.people.get(row.work.id) === person.id}
                      {disconnected}
                    />
                  {/if}
                  {#if row.attentionJob}
                    <div class="person-failed-job">
                      <Status tone="failed">{message("next.library.summary.jobAttention")}</Status>
                      <JobProgress job={row.attentionJob} person={person.name} {disconnected} />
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
                      {disconnected}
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
                  {#if multiSelectable}
                    <label class="person-select">
                      <input
                        type="checkbox"
                        checked={selectedIds.has(person.id)}
                        aria-label={message("next.library.multiSelect.selectPerson", { name: person.name })}
                        onchange={() => togglePerson(person.id)}
                      />
                    </label>
                  {/if}
                  <Avatar {person} />
                  <a href={personHref(person)}>{person.name}</a>
                  {#if person.relationship}<small>{person.relationship}</small>{/if}
                  {@render lineageBadges(person)}
                  <div class="person-action">
                    {#if summary.work && summary.attentionJob}
                      <JobProgress job={summary.attentionJob} person={person.name} {disconnected} />
                    {/if}
                    <PersonAction
                      {person}
                      {inventory}
                      {jobs}
                      work={summary.work ?? summary.attentionJob}
                      showWorkProgress={!summary.work || progressOwners.people.get(summary.work.id) === person.id}
                      {review}
                      {quickFix}
                      canEdit={!!unlist}
                      {disconnected}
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
            <span class="avatar" aria-hidden="true"><span class="avatar-initials" data-glyphs="1">?</span></span>
            <h2 id="library-unassigned-heading">{text.unassigned}</h2>
            <small>{text.unassignedHelp}</small>
          </div>
          {#if unlist && firstAssignable}
            <a class="ui-button" data-size="small" href={assignHref(firstAssignable)}>
              <WgseIcon name="person-genome" size={16} aria-hidden="true" />{text.choosePerson}
            </a>
          {:else if visibleUnassigned.some(fileIssue)}
            <button
              class="ui-button"
              data-size="small"
              type="button"
              onclick={() => review(visibleUnassigned.filter(fileIssue))}
            >
              <Wrench size={16} aria-hidden="true" />{text.reviewFix}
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
                showProgress={!job || progressOwners.files.get(job.id) === group.files[0].id}
                assign={!group.files.some(({ id }) => id === firstAssignable?.id)}
                microarrayStats={fileMicroarrayStats}
                {openViewer}
                {review}
                {unlist}
                {api}
                {onRepairSubmitted}
                {refreshLibrary}
              />
            </li>
          {/each}
        </ul>
      </div>
    </section>
  {/if}
{/if}
