<script lang="ts">
  import { message } from "../../locale.ts";
  import { ListChecks, ListTodo, UserPlus, Wrench } from "@lucide/svelte";
  import BatchAnalysisPicker from "../../batch/BatchAnalysisPicker.svelte";
  import BatchOutcomes from "../../batch/BatchOutcomes.svelte";
  import { batchText as batchCopy } from "../../batch/strings.ts";
  import type { BatchPlan } from "../../batch/plan.ts";
  import type { BatchOutcome, createBatchRun } from "../../batch/run.svelte.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import GenomeTable from "../../GenomeTable.svelte";
  import { ancestrySource, lineageOptions, supportsLineage } from "../../guided/ancestry.ts";
  import { localPath } from "../../guided/operations.ts";
  import { useSavedResults, type SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { Job, JobsApi, Progress } from "../../jobs/api.ts";
  import { bytes, jobHref } from "../../jobs/format.ts";
  import type { ActiveWork } from "../../jobs/rail.ts";
  import { sharedJobsStore } from "../../jobs/store.svelte.ts";
  import { historicYResultNotice, yResultForceNote } from "../../sample-sex.ts";
  import { preferredLineage, type LineageSummary } from "../../y-result.ts";
  import { diskSize, volumeName, type Disk, type GenomeFile, type JobUpdate, type Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import TermLink from "../learn/TermLink.svelte";
  import LibraryEmpty from "./LibraryEmpty.svelte";
  import StorageBreakdown from "./StorageBreakdown.svelte";
  import { latestMicroarrayStatsJob, type MicroarrayStatsRowAction } from "./microarray-stats.ts";
  import { fileIssue, isMicroarray } from "./model.ts";
  import { createPersonCalcRunner } from "./person-calc.svelte.ts";
  import { repairKey, type QuickFix } from "./repair-plan.ts";
  import { summarizeStorageBreakdown } from "./storage-breakdown.ts";

  let {
    people,
    unassigned,
    unlisted,
    files,
    jobs,
    api,
    onSubmitted,
    refreshLibrary,
    rail,
    jobProgress,
    progress,
    disks,
    disksStale,
    canAdd,
    review,
    unlist,
    restore,
    createPerson,
    installed,
    historyRevision,
    quickFix,
    batch,
    openViewer,
    confirmAnalysis,
    disconnected,
  }: {
    people: Person[];
    unassigned: GenomeFile[];
    unlisted: GenomeFile[];
    files: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
    refreshLibrary?: () => void;
    rail: ActiveWork;
    jobProgress: (job: Job) => Progress | undefined;
    progress: Record<string, JobUpdate>;
    disks: Disk[];
    disksStale: boolean;
    canAdd: boolean;
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    restore?: (file: GenomeFile) => void;
    createPerson?: () => void;
    installed: boolean;
    historyRevision: string;
    quickFix?: QuickFix;
    batch: ReturnType<typeof createBatchRun>;
    openViewer?: OpenViewer;
    confirmAnalysis?: (plan: BatchPlan, opener: HTMLElement) => void;
    disconnected?: boolean;
  } = $props();
  const { remote } = desktopLocation();
  const needsFix = $derived(files.filter(fileIssue));
  const singleFix = $derived(needsFix.length === 1 ? needsFix[0] : undefined);
  const storage = $derived(summarizeStorageBreakdown(files));
  const lineageOps = new Set(["lineage/y", "lineage/mt"]);
  const chipOps = new Set(["microarray/identify"]);
  const lineageFilesRevision = $derived(
    people
      .flatMap(({ files }) =>
        files
          .filter((file) => file.path && ancestrySource(file.path) && supportsLineage(file.path, "y"))
          .map((file) => `${file.id}:${file.generation ?? ""}:${file.status}:${file.size_gb}`)
      )
      .sort()
      .join("|")
  );
  const history = useSavedResults(
    () =>
      people.flatMap(({ files }) =>
        files.flatMap((file) =>
          file.status === "ready" && file.path && ancestrySource(file.path) && supportsLineage(file.path, "y")
            ? [file.path]
            : []
        )
      ),
    () => `${historyRevision}|${lineageFilesRevision}`,
    () => installed,
    lineageOps
  );
  const rawFiles = $derived(
    files.filter(
      (file) => isMicroarray(file) && file.status === "ready" && !fileIssue(file) && file.path && localPath(file.path)
    )
  );
  const rawFilesRevision = $derived(
    rawFiles
      .map((file) => `${file.id}:${file.generation ?? ""}:${file.status}:${file.size_gb}`)
      .sort()
      .join("|")
  );
  const chipHistory = useSavedResults(
    () => (remote() ? [] : rawFiles.flatMap(({ path }) => (path ? [path] : []))),
    () => `${historyRevision}|${rawFilesRevision}`,
    () => installed && !remote(),
    chipOps
  );
  const chipSaved = $derived(
    rawFiles.flatMap((file) => {
      if (!file.path) return [];
      const lookup = chipHistory.forSource(file.path);
      return lookup.state === "ready"
        ? lookup.jobs.filter((job) => job.op === "microarray/identify").map((job) => ({ file, job }))
        : [];
    })
  );
  const jobsStore = sharedJobsStore();
  const calc = jobsStore
    ? createPersonCalcRunner({
        jobs: () => jobsStore,
        onSubmitted: (id) => onSubmitted?.(id),
        onSucceeded: () => chipHistory.retry(),
      })
    : undefined;
  const microarrayStats = $derived.by((): MicroarrayStatsRowAction | undefined =>
    calc && installed && !remote()
      ? {
          calc,
          api,
          scopeKey: (file: GenomeFile, owner?: Person) => `${owner?.id ?? "unassigned"}:${file.id}`,
          origin: (owner?: Person) => ({ surface: "library", ...(owner ? { people: [owner.name] } : {}) }),
          latestJob: (file: GenomeFile) => latestMicroarrayStatsJob(file, chipSaved),
          onSubmitted,
        }
      : undefined
  );
  let details = $state(false);

  function lineage(person: Person, line: "y" | "mt"): LineageSummary | undefined {
    const operation = lineageOptions.find(({ key }) => key === line)?.op;
    if (!operation) return;
    const candidates: { job: SavedResult; file: GenomeFile }[] = [];
    let checking = false;
    for (const file of person.files) {
      const { path, status } = file;
      if (status !== "ready" || !path || !supportsLineage(path, line)) continue;
      const lookup = history.forSource(path);
      if (lookup.state === "ready")
        candidates.push(...lookup.jobs.filter(({ op }) => op === operation).map((job) => ({ job, file })));
      else if (lookup.state === "checking") checking = true;
    }
    const saved = preferredLineage(candidates, person, checking);
    if (!saved) return;
    const value = saved.job.result?.metrics?.haplogroup;
    if (typeof value !== "string") return;
    const notice = historicYResultNotice(saved.job, person, saved.file);
    return {
      value,
      note: yResultForceNote(saved.job),
      metrics: saved.job.result?.metrics,
      ...(notice ? { notice, href: jobHref(saved.job.id) } : {}),
    };
  }

  function diskBudget(disk: Disk) {
    if (disk.reserved_gb === null)
      return disk.known_reserved_gb > 0
        ? text.diskSomeEstimated(diskSize(disk.known_reserved_gb))
        : text.diskBudgetUnknown;
    return disk.reserved_gb > 0 ? text.diskBudget(diskSize(disk.reserved_gb)) : "";
  }
</script>

{#if rail.attention}
  <aside class="notice library-notice">
    <ListTodo size={18} aria-hidden="true" />
    <div><strong>{message("next.intake.attentionCount", { count: rail.attention })}</strong></div>
    <div class="library-notice-actions">
      <a class="ui-button" data-size="small" href="/next/jobs">{message("next.intake.reviewJobs")}</a>
    </div>
  </aside>
{/if}
{#if !people.length && !files.length}
  <LibraryEmpty {canAdd} {createPerson} />
{:else}
  {#if needsFix.length || batch.progress}
    <aside class="notice library-notice">
      {#if batch.plan?.staleReason && batch.progress}<ListChecks size={18} aria-hidden="true" />
      {:else}<Wrench size={18} aria-hidden="true" />{/if}
      <div>
        {#if batch.progress}
          <strong role="status">{batch.progress.label}</strong>
          <progress aria-label={batch.progress.label} max={batch.progress.total} value={batch.progress.complete}
          ></progress>
        {:else}
          <strong>{text.reviewCount(needsFix.length)}</strong>
          <span>{singleFix ? `${singleFix.name} · ${fileIssue(singleFix)}` : text.reviewFixHelp}</span>
        {/if}
      </div>
      {#if batch.progress || (quickFix && quickFix.count() && !batch.busy) || needsFix.length}
        <div class="library-notice-actions">
          {#if batch.progress}
            <button
              type="button"
              class="ui-button"
              data-size="small"
              disabled={batch.stopping && !batch.cancelError}
              onclick={batch.cancel}
            >
              {batchCopy.cancelRemaining}
            </button>
          {/if}
          {#if quickFix && quickFix.count() && !batch.busy}
            <button
              type="button"
              class="ui-button"
              data-kind="primary"
              data-size="small"
              onclick={(event) => quickFix?.open(event.currentTarget)}
            >
              {text.quickFix(quickFix.count())}
            </button>
          {/if}
          {#if needsFix.length}
            <button type="button" class="ui-button" data-size="small" onclick={() => review(needsFix)}>
              {text.reviewFix}
            </button>
            <button
              type="button"
              class="ui-button"
              data-kind="quiet"
              data-size="small"
              aria-expanded={details}
              aria-controls="library-repair-details"
              onclick={() => {
                details = !details;
              }}
            >
              {text.details}
            </button>
          {/if}
        </div>
      {/if}
      {#if batch.cancelError}<p role="alert">{batch.cancelError}</p>{/if}
      {#if needsFix.length}
        <p id="library-repair-details" hidden={!details}>{text.repairDetails}</p>
      {/if}
    </aside>
  {/if}
  {#if confirmAnalysis && people.length}
    <BatchAnalysisPicker {people} {jobs} busy={batch.busy} reserved={batch.isReserved} confirm={confirmAnalysis} />
  {/if}
  {#if batch.outcomes.length}
    <BatchOutcomes outcomes={batch.outcomes} succeeded={batch.succeeded} {people}>
      {#snippet action(outcome: BatchOutcome)}
        {@const file = !outcome.item.resultHref && needsFix.find((file) => repairKey(file) === outcome.item.sourceKey)}
        {#if file && outcome.state === "failed"}
          <button type="button" class="ui-button" data-size="small" onclick={() => review([file])}>
            {text.reviewFix}
          </button>
        {:else if batch.canRetry(outcome.item)}
          <button type="button" class="ui-button" data-size="small" onclick={() => batch.retry(outcome.item)}>
            {message("next.ui.routes.libraryPage.retry-submission")}
          </button>
        {/if}
      {/snippet}
    </BatchOutcomes>
  {/if}
  {#if createPerson}
    <div class="library-actions">
      <button type="button" class="ui-button" data-size="small" onclick={createPerson}>
        <UserPlus size={16} aria-hidden="true" />{message("next.library.personCreate.action")}
      </button>
    </div>
  {/if}
  <StorageBreakdown {files} />
  <GenomeTable
    {people}
    {unassigned}
    inventory={files}
    {jobs}
    liveWork={rail.activeByPerson}
    attentionWork={rail.attentionByPerson}
    activePaths={rail.activePaths}
    {jobProgress}
    {progress}
    {review}
    {unlist}
    {lineage}
    {quickFix}
    {microarrayStats}
    {openViewer}
    {disconnected}
    {api}
    onRepairSubmitted={onSubmitted}
    {refreshLibrary}
  />
{/if}
{#if disks.length || storage.totalBytes > 0}
  <ul class="disk-note library-storage" aria-label={text.diskSpace}>
    {#if storage.totalBytes > 0}<li>
        {bytes(storage.totalBytes)}
        {message("next.ui.routes.libraryPage.of-genome-files")}
      </li>{/if}
    {#each disks as disk (disk.id)}
      {@const budget = diskBudget(disk)}
      <li>{text.freeOn(diskSize(disk.free_gb), volumeName(disk.name) || text.local)}{budget ? ` · ${budget}` : ""}</li>
    {/each}
  </ul>
  {#if disksStale}<p class="disk-note">{text.diskEstimateStale}</p>{/if}
{/if}
{#if files.length}
  <p class="disk-note library-file-help">
    <TermLink mode="tooltip" term="bam" /><span class="term-sep" aria-hidden="true">·</span><TermLink
      mode="tooltip"
      term="cram"
    /><span class="term-sep" aria-hidden="true">·</span><TermLink mode="tooltip" term="fastq" /><span
      class="term-sep"
      aria-hidden="true"
    >
      ·
    </span><TermLink mode="tooltip" term="vcf" /><span class="term-sep" aria-hidden="true">·</span><TermLink
      mode="tooltip"
      term="kit"
    /><span class="term-sep" aria-hidden="true">·</span><a href="/next/learn/files">
      {message("next.learn.lesson.files.title")}
    </a>
  </p>
{/if}
{#if restore && unlisted.length}
  <details class="unlisted-files">
    <summary>{text.unlistedFiles} ({unlisted.length})</summary>
    <ul>
      {#each unlisted as file (file.id)}
        <li>
          <div>
            <span class="tag">{file.tag}</span> <span class="filename">{file.name}</span>
            {#if file.location}<div class="library-path">{file.location}</div>{/if}
          </div>
          <button
            type="button"
            class="ui-button"
            aria-label={text.restoreNamed(file.name, file.location)}
            onclick={() => restore?.(file)}
          >
            {text.restoreFile}
          </button>
        </li>
      {/each}
    </ul>
  </details>
{/if}
