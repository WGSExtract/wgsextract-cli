<script lang="ts">
  import ReadDiagnostics from "./ReadDiagnostics.svelte";
  import { ChevronRight, Wrench } from "@lucide/svelte";
  import { inlineType } from "../../../../app/shared/artifact-type.ts";
  import ArtifactActions from "../../components/ArtifactActions.svelte";
  import { canNativeOpen } from "../../components/artifact-actions.ts";
  import Status from "../../components/Status.svelte";
  import YHaplogroup from "../../components/YHaplogroup.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import { localPath } from "../../guided/operations.ts";
  import { fileDetailOps, useSavedResults } from "../../guided/saved-results.svelte.ts";
  import WgseIcon from "../../icons/WgseIcon.svelte";
  import { fileTagIcon } from "../../icons/wgse-icons.ts";
  import { active, type Job, type JobsApi } from "../../jobs/api.ts";
  import { bytes, jobHref, time } from "../../jobs/format.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { jobsText, statusLabel as jobStatusText } from "../../jobs/text.ts";
  import { LibraryError, setFileOrigin, type LibraryAction } from "../../library-edit.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { historicYResultNotice, yResultForceNote } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import ViewerButton from "../access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../access/viewer.ts";
  import TermLink from "../learn/TermLink.svelte";
  import {
    dedupeSavedResults,
    fileFormatBadge,
    matchFileJobs,
    savedResultSnippet,
    savedResultTitle,
  } from "./file-detail.ts";
  import { fileOriginSavedOps, isInspectableFile } from "./file-origin.ts";
  import FileActions from "./FileActions.svelte";
  import FileMenuItems from "./FileMenuItems.svelte";
  import FileOriginBadges from "./FileOriginBadges.svelte";
  import FileQualityCard from "./FileQualityCard.svelte";
  import JobProgress from "./JobProgress.svelte";
  import type { LibraryManage } from "./metadata-text.ts";
  import {
    buildReference,
    fileHref,
    fileIssue,
    fileUnverified,
    genomeGroups,
    isAlignment,
    isCfasta,
    isGeneratedFile,
    isHfasta,
    isMicroarray,
    isVariant,
    onlineOnlyReason,
    referenceIssue,
    relativeFolder,
    sourceFolder,
  } from "./model.ts";
  import { createPersonCalcRunner } from "./person-calc.svelte.ts";
  import type { PersonCalcOp } from "./person-calc.ts";
  import PersonCoverage from "./PersonCoverage.svelte";
  import PersonFileOrigin from "./PersonFileOrigin.svelte";
  import PersonMicroarrayStats from "./PersonMicroarrayStats.svelte";
  import { classifyStorageCategory } from "./storage-breakdown.ts";

  let {
    file,
    person,
    unassigned = [],
    inventory,
    jobs: store,
    api,
    libraryEdit,
    review,
    refreshLibrary,
    onSubmitted,
    installed,
    historyRevision,
    openViewer,
    libraryManage,
  }: {
    file: GenomeFile;
    person?: Person;
    unassigned?: GenomeFile[];
    inventory: GenomeFile[];
    jobs: JobsStore;
    api?: JobsApi;
    libraryEdit?: { version?: string; open: (action: LibraryAction) => void; changed: (feedback: string) => void };
    review: (files: GenomeFile[]) => void;
    refreshLibrary?: () => void;
    onSubmitted?: (id: string) => void;
    installed: boolean;
    historyRevision: string;
    openViewer?: OpenViewer;
    libraryManage?: LibraryManage;
  } = $props();

  const { remote } = desktopLocation();

  const ownerFiles = $derived(person ? person.files : unassigned);
  const pairGroup = $derived(genomeGroups(ownerFiles).find((group) => group.files.some(({ id }) => id === file.id)));
  const pairFiles = $derived(pairGroup?.files ?? [file]);
  const isPaired = $derived(pairFiles.length > 1);
  const primaryPairFile = $derived(isPaired ? (pairFiles[0] ?? file) : file);
  const secondaryPairFile = $derived(isPaired ? pairFiles[1] : undefined);
  const displayName = $derived(isPaired && pairFiles[0]?.id === file.id ? (pairGroup?.name ?? file.name) : file.name);
  const copy = $derived(
    file.compressed_copy_id ? ownerFiles.find(({ id }) => id === file.compressed_copy_id) : undefined
  );
  const related = $derived(copy ? [...pairFiles, copy] : pairFiles);
  const orderedTransfers = $derived([file, ...related.filter((item) => item.id !== file.id)]);

  const kindIcon = $derived(fileTagIcon(file.tag));
  const formatBadge = $derived(fileFormatBadge(file.tag));
  const referenceBuild = $derived(buildReference(file));
  const folder = $derived(remote() ? relativeFolder(file.folder) : sourceFolder(file));
  const totalBytes = $derived(pairFiles.reduce((sum, item) => sum + item.size_gb, 0) * 1e9);

  const pendingJob = $derived.by(() => {
    const target = copy?.status === "being_made" ? copy : file;
    return target.job ? store.jobs.get(target.job) : undefined;
  });
  const pending = $derived(related.some(({ status }) => status === "being_made"));
  const building = $derived(pending && Boolean(pendingJob && active(pendingJob)));
  const issue = $derived(related.map(fileIssue).find(Boolean));
  const onlineOnlyMessage = $derived(onlineOnlyReason(related));
  const onlineOnly = $derived(onlineOnlyMessage !== undefined);
  const unverified = $derived(related.some(fileUnverified));
  const referenceWarning = $derived.by(() => {
    const missing = related.find((candidate) => referenceIssue(candidate));
    if (!missing) return undefined;
    const statusText = referenceIssue(missing);
    return missing.ref ? `${missing.ref}: ${statusText}` : statusText;
  });
  const statusTone = $derived(
    building
      ? "being_made"
      : issue
        ? "needs_fix"
        : onlineOnly || pending || unverified || file.tag === "FASTQ"
          ? "neutral"
          : "ready"
  );
  const statusLabel = $derived(
    building
      ? text.beingMade
      : issue
        ? message("next.files.needsFix")
        : onlineOnly
          ? text.onlineOnly
          : pending || unverified
            ? text.checkBeforeUse
            : file.tag === "FASTQ"
              ? text.rawReads
              : text.ready
  );
  const statusReason = $derived(
    building
      ? pendingJob?.cancel_requested
        ? jobsText.stopping
        : pendingJob?.status === "queued"
          ? text.queued
          : undefined
      : issue !== undefined && issue !== text.needsFix
        ? issue
        : (onlineOnlyMessage ?? referenceWarning)
  );

  const transfers = $derived(
    orderedTransfers.flatMap((item) =>
      item.status !== "being_made" && item.status !== "online_only" && /^[a-f0-9]{64}$/.test(item.id)
        ? [{ name: item.name, target: `library/${item.id}`, size: item.size_gb * 1e9 }]
        : []
    )
  );

  let originBusy = $state(false);
  let actionError = $state("");
  $effect(() => {
    void file.id;
    actionError = "";
  });

  const unlist = $derived(
    libraryEdit ? (target: GenomeFile) => libraryEdit.open({ kind: "file", file: target, listed: false }) : undefined
  );
  const moveFile = $derived(
    libraryEdit && person
      ? (target: GenomeFile) => libraryEdit.open({ kind: "move", file: target, currentPersonId: person.id })
      : undefined
  );

  async function handleToggleOrigin(target: GenomeFile) {
    if (!libraryEdit?.version || originBusy) return;
    originBusy = true;
    actionError = "";
    try {
      await setFileOrigin(
        target.id,
        isGeneratedFile(target) ? "lab" : "generated",
        libraryEdit.version,
        AbortSignal.timeout(10_000)
      );
      libraryEdit.changed(message("next.files.originUpdated"));
    } catch (reason) {
      if (
        reason instanceof LibraryError &&
        (reason.code === "library_changed" || reason.code === "library_saved_refresh_required")
      ) {
        actionError =
          reason.code === "library_saved_refresh_required" ? text.librarySavedRefreshRequired : text.libraryChanged;
        libraryEdit.changed(actionError);
      } else {
        actionError = text.libraryEditFailed;
      }
    } finally {
      originBusy = false;
    }
  }

  const savedSourcePaths = $derived(
    remote() || file.status !== "ready" || !file.path || !localPath(file.path) ? [] : [file.path]
  );
  const fileHistoryRevision = $derived.by(() => {
    const fileKey = pairFiles
      .map((item) => `${item.id}:${item.generation ?? ""}:${item.status}:${item.size_gb}`)
      .sort()
      .join("|");
    const succeededKey = store.snapshot
      .filter(({ op, status }) => status === "succeeded" && fileDetailOps.has(op))
      .map(({ id }) => id)
      .sort()
      .join(",");
    return `${historyRevision}|${fileKey}|${succeededKey}`;
  });
  const history = useSavedResults(
    () => savedSourcePaths,
    () => fileHistoryRevision,
    () => installed && !remote(),
    fileDetailOps
  );

  const calc = createPersonCalcRunner({
    person: () => person,
    jobs: () => store,
    onSubmitted: (id) => onSubmitted?.(id),
    onSucceeded: (op) => {
      if (op === "qc/coverage") refreshLibrary?.();
      history.retry();
    },
  });

  const savedLookups = $derived(savedSourcePaths.map((path) => history.forSource(path)));
  const isHistoryChecking = $derived(savedLookups.some((lookup) => lookup.state === "checking"));
  const savedJobs = $derived(dedupeSavedResults(savedLookups));
  const savedForMicroarray = $derived(savedJobs.map((job) => ({ file, job })));
  const originResults = $derived(savedJobs.filter((job) => fileOriginSavedOps.has(job.op)));
  const originLabels = $derived(new Map([[file.id, displayName]]));

  const cardProgressJobIds = $derived.by(() => {
    const ids: Record<string, true> = Object.create(null) as Record<string, true>;
    const scopeId = person?.id ?? "unassigned";
    const claimCard = (op: PersonCalcOp, targetFile: GenomeFile) => {
      const id = calc.stateFor(op, `${scopeId}:${targetFile.id}`, targetFile.path).jobId;
      if (id) ids[id] = true;
    };
    if (isMicroarray(file)) claimCard("microarray/identify", file);
    if (isAlignment(file)) {
      if (file.status !== "being_made" && file.status !== "online_only") claimCard("qc/coverage", file);
      if (isInspectableFile(file)) claimCard("inspect", file);
    }
    if (file.tag === "FASTQ") {
      if (isInspectableFile(file)) claimCard("inspect", file);
      claimCard("qc/fastqc", primaryPairFile);
    }
    if (isVariant(file)) {
      if (isInspectableFile(file)) claimCard("inspect", file);
      claimCard("qc/vcf", file);
    }
    if (isCfasta(file)) claimCard("inspect", file);
    return ids;
  });

  const savedJobIds = $derived(new Set(savedJobs.map(({ id }) => id)));
  const linkedJobs = $derived(
    matchFileJobs(store.jobs.values(), related, inventory).filter(
      (job) => active(job) || job.status !== "succeeded" || !savedJobIds.has(job.id)
    )
  );

  function jobStatusTone(job: Job): "ready" | "needs_fix" | "being_made" | "neutral" {
    if (active(job)) return "being_made";
    if (job.status === "failed") return "needs_fix";
    if (job.status === "succeeded") return "ready";
    return "neutral";
  }

  function jobStatusLabel(job: Job): string {
    if (job.cancel_requested && active(job)) return jobsText.stopping;
    return jobStatusText[job.status];
  }
</script>

{#snippet libraryMenu(close: () => void)}
  {#if unlist}
    <FileMenuItems
      files={related}
      {person}
      manage={libraryManage}
      onManageError={(msg: string) => {
        actionError = msg;
      }}
      review={issue && !remote() ? undefined : review}
      {unlist}
      toggleOrigin={libraryEdit?.version ? handleToggleOrigin : undefined}
      {moveFile}
      onAct={(callback: () => void) => {
        close();
        callback();
      }}
      onDone={close}
    />
  {/if}
{/snippet}

<article class="file-detail">
  <header class="sheet sheet-pad file-header-card">
    <div class="file-header-top">
      <div class="file-title-wrap">
        {#if kindIcon}<WgseIcon name={kindIcon} size={18} class="file-header-icon" aria-hidden="true" />{/if}
        <h1><bdi class="filename">{displayName}</bdi></h1>
      </div>
      <div class="file-header-status">
        <Status tone={statusTone}>{statusLabel}</Status>
        {#if statusReason}<small>{statusReason}</small>{/if}
      </div>
    </div>

    <div class="file-header-badges">
      <span class="tag" data-category={classifyStorageCategory(file)}>
        {#if formatBadge.term}
          <TermLink mode="tooltip" term={formatBadge.term}>{formatBadge.label}</TermLink>
        {:else}
          {formatBadge.label}
        {/if}
      </span>
      <FileOriginBadges {file} primary={related.every((item) => item.primary)} />
      {#if person && file.tag === "FASTQ" && file.primary}<ReadDiagnostics {person} />{/if}
      {#if referenceBuild}
        <span class="tag ref-pill">{referenceBuild}</span>
      {/if}
      {#if isPaired}
        <span class="tag">{message("next.files.paired")}</span>
      {/if}
    </div>

    <dl class="file-header-facts">
      {#if totalBytes > 0}
        <div>
          <dt>{message("next.fileDetail.size")}</dt>
          <dd>{bytes(totalBytes)}</dd>
        </div>
      {/if}
      {#if folder}
        <div>
          <dt>{message("next.fileDetail.folder")}</dt>
          <dd class="mono"><bdi>{folder}</bdi></dd>
        </div>
      {/if}
      {#if file.caller}
        <div>
          <dt>{message("next.fileOrigin.caller")}</dt>
          <dd>{file.caller}</dd>
        </div>
      {/if}
      {#if file.kit}
        <div>
          <dt>{message("next.microarrayStats.chip")}</dt>
          <dd>{file.kit}</dd>
        </div>
      {/if}
    </dl>

    {#if isPaired}
      <div class="paired-mates">
        <span class="paired-mates-label">{message("next.fileDetail.pairedMates")}</span>
        <ul class="paired-mates-list">
          {#each pairFiles as member (member.id)}
            <li>
              {#if member.id === file.id}
                <bdi class="filename">{member.name}</bdi>
              {:else}
                <a class="mate-link" href={fileHref(person, member)}><bdi class="filename">{member.name}</bdi></a>
              {/if}
              {#if member.size_gb > 0}
                <span class="mate-size">{bytes(member.size_gb * 1e9)}</span>
              {/if}
            </li>
          {/each}
        </ul>
      </div>
    {/if}

    {#if actionError}
      <p class="library-edit-error" role="alert">{actionError}</p>
    {/if}

    <div class="file-header-actions">
      {#if issue && !remote()}
        <button type="button" class="ui-button" data-kind="primary" data-size="small" onclick={() => review(related)}>
          <Wrench size={16} aria-hidden="true" />{text.reviewFix}
        </button>
      {/if}
      {#if openViewer && file.status !== "being_made" && viewerFormat(file.name)}
        <ViewerButton entry={libraryViewerEntry(file, person?.name)} open={openViewer} small />
      {/if}
      {#if copy && copy.status !== "being_made" && openViewer}
        <ViewerButton
          entry={libraryViewerEntry(copy, person?.name)}
          open={openViewer}
          label={message("next.files.viewCompressedCopy")}
          small
        />
      {/if}
      {#if installed && transfers[0]}
        {@const item = transfers[0]}
        <ArtifactActions
          name={item.name}
          target={item.target}
          viewable={!!inlineType(item.name, item.size)}
          nativeOpen={canNativeOpen(item.name)}
          extra={transfers.slice(1)}
          buttonKind="default"
          menuLabel={text.fileActions(displayName)}
          extraMenu={unlist ? libraryMenu : undefined}
        />
      {:else if unlist}
        <FileActions
          files={related}
          label={displayName}
          {person}
          manage={libraryManage}
          onManageError={(msg: string) => {
            actionError = msg;
          }}
          review={issue && !remote() ? undefined : review}
          {unlist}
          toggleOrigin={libraryEdit?.version ? handleToggleOrigin : undefined}
          {moveFile}
        />
      {/if}
    </div>
  </header>

  {#if isMicroarray(file)}
    <PersonMicroarrayStats
      files={[file]}
      {file}
      {person}
      select={() => {}}
      saved={savedForMicroarray}
      loading={isHistoryChecking}
      {installed}
      showSource={false}
      {calc}
      {api}
      {onSubmitted}
    />
  {/if}

  {#if isAlignment(file)}
    {#if file.status !== "being_made" && file.status !== "online_only"}
      <PersonCoverage
        collapseSequencingDetails={false}
        showSize={false}
        showReference={false}
        results={originResults}
        files={[file]}
        {file}
        {person}
        select={() => {}}
        {installed}
        showSource={false}
        {calc}
        {api}
        {onSubmitted}
      />
    {/if}
    {#if isInspectableFile(file)}
      <PersonFileOrigin
        sequencingInCoverage={file.status !== "being_made" && file.status !== "online_only"}
        files={[file]}
        {file}
        {person}
        select={() => {}}
        results={originResults}
        loading={isHistoryChecking}
        {installed}
        showSource={false}
        {calc}
        {api}
        {onSubmitted}
      />
    {/if}
  {/if}

  {#if file.tag === "FASTQ"}
    {#if isInspectableFile(file)}
      <PersonFileOrigin
        files={[file]}
        {file}
        labels={originLabels}
        {person}
        select={() => {}}
        results={originResults}
        loading={isHistoryChecking}
        {installed}
        showSource={false}
        {calc}
        {api}
        {onSubmitted}
      />
    {/if}
    <FileQualityCard
      kind="fastqc"
      {file}
      primaryFile={primaryPairFile}
      mate={secondaryPairFile}
      {person}
      results={savedJobs}
      loading={isHistoryChecking}
      {installed}
      {calc}
      {api}
      {onSubmitted}
    />
  {/if}

  {#if isVariant(file)}
    {#if isInspectableFile(file)}
      <PersonFileOrigin
        files={[file]}
        {file}
        {person}
        select={() => {}}
        results={originResults}
        loading={isHistoryChecking}
        {installed}
        showSource={false}
        {calc}
        {api}
        {onSubmitted}
      />
    {/if}
    <FileQualityCard
      kind="vcf"
      {file}
      {person}
      results={savedJobs}
      loading={isHistoryChecking}
      {installed}
      {calc}
      {api}
      {onSubmitted}
    />
  {/if}

  {#if isCfasta(file)}
    <FileQualityCard
      kind="cfasta"
      {file}
      {person}
      results={savedJobs}
      loading={isHistoryChecking}
      {installed}
      {calc}
      {api}
      {onSubmitted}
    />
  {/if}

  {#if isHfasta(file)}
    <FileQualityCard
      kind="hfasta"
      {file}
      {person}
      results={savedJobs}
      loading={isHistoryChecking}
      {installed}
      {calc}
      {api}
      {onSubmitted}
    />
  {/if}

  <section class="person-section" id="file-results-jobs" aria-labelledby="file-results-jobs-heading">
    <div class="person-section-head">
      <h2 id="file-results-jobs-heading">{message("next.fileDetail.resultsSection")}</h2>
    </div>
    {#if linkedJobs.length}
      <div class="file-results-block">
        <h3 class="file-results-subheading">{message("next.fileDetail.jobsHeading")}</h3>
        <ul class="sheet sheet-rows file-jobs-list">
          {#each linkedJobs as job (job.id)}
            <li class="sheet-row file-job-row">
              <div class="sheet-row-main">
                <div class="file-job-head">
                  <strong>{savedResultTitle(job)}</strong>
                  <Status tone={jobStatusTone(job)}>{jobStatusLabel(job)}</Status>
                </div>
                {#if active(job) && !cardProgressJobIds[job.id]}
                  <JobProgress {job} />
                {:else if !active(job)}
                  <small>{time(job.finished ?? job.created, true)}</small>
                {/if}
              </div>
              <a class="result-link" href={jobHref(job.id)}>
                {active(job) ? message("next.context.viewJob") : text.viewResult}<ChevronRight
                  size={16}
                  aria-hidden="true"
                />
              </a>
            </li>
          {/each}
        </ul>
      </div>
    {/if}

    {#if savedJobs.length}
      <div class="file-results-block">
        {#if linkedJobs.length}
          <h3 class="file-results-subheading">{message("next.fileDetail.savedResultsHeading")}</h3>
        {/if}
        <ul class="sheet sheet-rows file-results-list">
          {#each savedJobs as job (job.id)}
            {@const snippet = savedResultSnippet(job, file.path ?? file.location)}
            {@const yNote = yResultForceNote(job)}
            {@const yHistoric = historicYResultNotice(job, person, file)}
            <li class="sheet-row file-result-row">
              <div class="sheet-row-main">
                <strong>{savedResultTitle(job)}</strong>
                {#if snippet}
                  <div class="file-result-summary">
                    {#if snippet.isY}
                      <YHaplogroup value={snippet.value} note={yNote} metrics={job.result?.metrics} mode="compact" />
                    {:else}
                      <span>{snippet.value}</span>
                      {#if yNote}<small>{yNote}</small>{/if}
                    {/if}
                    {#if snippet.evidence}<small>{snippet.evidence}</small>{/if}
                  </div>
                {:else if yNote}
                  <small>{yNote}</small>
                {/if}
                {#if yHistoric}<small>{yHistoric}</small>{/if}
                {#if job.finished}<small>{time(job.finished, true)}</small>{/if}
              </div>
              <a class="result-link" href={jobHref(job.id)}>
                {text.viewResult}<ChevronRight size={16} aria-hidden="true" />
              </a>
            </li>
          {/each}
        </ul>
      </div>
    {:else if !linkedJobs.length}
      <div class="sheet sheet-pad">
        <p class="file-results-empty">{message("next.fileDetail.noResults")}</p>
      </div>
    {/if}
  </section>
</article>

<style>
  .file-detail {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--section-gap, 20px);
    min-inline-size: 0;
  }
  .file-header-card {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-inline-size: 0;
  }
  .file-header-top {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px 16px;
    min-inline-size: 0;
  }
  .file-title-wrap {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    flex: 1 1 16rem;
    min-inline-size: 0;
  }
  .file-title-wrap :global(.file-header-icon) {
    flex: none;
    margin-block-start: 4px;
    color: var(--c-text-2);
  }
  .file-title-wrap h1 {
    margin: 0;
    font-size: clamp(1.1rem, 2.2vw, 1.45rem);
    line-height: 1.3;
    min-inline-size: 0;
    overflow-wrap: anywhere;
  }
  .file-title-wrap .filename {
    font-family: var(--font-mono);
    font-weight: 650;
    letter-spacing: -0.01em;
    overflow-wrap: anywhere;
  }
  .file-header-status {
    display: grid;
    justify-items: end;
    gap: 2px;
    flex: 0 1 auto;
    margin-inline-start: auto;
    text-align: end;
  }
  .file-header-status small {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    overflow-wrap: anywhere;
  }
  .file-header-badges {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .ref-pill {
    font-variant-numeric: tabular-nums;
  }
  .file-header-facts {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 20px;
    margin: 0;
  }
  .file-header-facts > div {
    min-inline-size: 0;
    max-inline-size: 100%;
  }
  .file-header-facts dt {
    color: var(--c-text-2);
    font-size: 12px;
  }
  .file-header-facts dd {
    margin: 2px 0 0;
    font-size: 14px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .file-header-facts dd.mono {
    font-family: var(--font-mono);
    font-size: var(--fs-xs);
    font-weight: 500;
  }
  .paired-mates {
    display: grid;
    gap: 4px;
    padding-block-start: 8px;
    border-block-start: 1px solid color-mix(in srgb, var(--c-border) 55%, transparent);
  }
  .paired-mates-label {
    color: var(--c-text-2);
    font-size: 12px;
  }
  .paired-mates-list {
    display: grid;
    gap: 4px;
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .paired-mates-list li {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 4px 10px;
    font-size: var(--fs-xs);
    min-inline-size: 0;
  }
  .paired-mates-list .filename {
    font-family: var(--font-mono);
    font-weight: 500;
    overflow-wrap: anywhere;
  }
  .mate-link {
    color: var(--c-primary);
    text-decoration: none;
  }
  .mate-link:hover,
  .mate-link:focus-visible {
    text-decoration: underline;
    text-underline-offset: 0.18em;
  }
  .mate-size {
    color: var(--c-text-2);
    font-variant-numeric: tabular-nums;
  }
  .file-header-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    min-inline-size: 0;
  }
  .file-header-actions:empty {
    display: none;
  }
  .file-results-block {
    display: grid;
    gap: 8px;
  }
  .file-results-block + .file-results-block {
    margin-block-start: 12px;
  }
  .file-results-subheading {
    margin: 0;
    font-size: var(--fs-xs);
    font-weight: 600;
    color: var(--c-text-2);
  }
  .file-jobs-list,
  .file-results-list {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .file-job-row,
  .file-result-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 16px;
    min-inline-size: 0;
  }
  .file-job-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 10px;
  }
  .file-result-summary {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 4px 10px;
    font-size: 13px;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .file-result-summary small,
  .file-job-row small,
  .file-result-row small {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
  .result-link {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    color: var(--c-primary);
    font-size: var(--fs-sm);
    font-weight: 500;
    text-decoration: none;
    white-space: nowrap;
  }
  .result-link:hover,
  .result-link:focus-visible {
    text-decoration: underline;
    text-underline-offset: 0.18em;
  }
  .file-results-empty {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  @media (max-width: 600px) {
    .file-header-status {
      justify-items: start;
      margin-inline-start: 0;
      text-align: start;
    }
  }
</style>
