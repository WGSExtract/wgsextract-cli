<script lang="ts">
  import { inlineType } from "../../../../app/shared/artifact-type.ts";
  import { canNativeOpen } from "../../components/artifact-actions.ts";
  import ArtifactActions from "../../components/ArtifactActions.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import Status from "../../components/Status.svelte";
  import WgseIcon from "../../icons/WgseIcon.svelte";
  import { fileTagIcon } from "../../icons/wgse-icons.ts";
  import { formatPercent } from "../../coverage/model.ts";
  import { taskHref, toolTaskHref } from "../../tasks/routes.ts";
  import { active, type Job, type JobsApi, type OnlineOnlyApproval } from "../../jobs/api.ts";
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import { getProgressClaims } from "../../jobs/progress-claims.svelte.ts";
  import { bytes, jobHref, percent } from "../../jobs/format.ts";
  import { jobsText } from "../../jobs/text.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import ViewerButton from "../access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../access/viewer.ts";
  import TermLink from "../learn/TermLink.svelte";
  import FileActions from "./FileActions.svelte";
  import FileMenuItems from "./FileMenuItems.svelte";
  import FileOriginBadges from "./FileOriginBadges.svelte";
  import type { LibraryManage } from "./metadata-text.ts";
  import { extractMicroarrayStatsSummary, type MicroarrayStatsRowAction } from "./microarray-stats.ts";
  import { canCalculateMicroarrayStats } from "./person-calc.ts";
  import InlineRepairAction from "../../tools/InlineRepairAction.svelte";
  import type { VerifyRepairOutcome } from "../../tools/inline-repair.ts";
  import { staleIndexRebuildRepair, verifyIndexRepair } from "./repair-plan.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";
  import type { ReadGroup } from "./read-pairs.ts";
  import { classifyStorageCategory } from "./storage-breakdown.ts";
  import {
    assignHref,
    buildReference,
    coverageDepth,
    fileHref,
    fileIssue,
    fileUnverified,
    isAlignment,
    onlineOnlyReason,
    referenceIssue,
    sourceFolder,
  } from "./model.ts";

  const { installed, remote } = desktopLocation();
  let {
    group,
    copy,
    person,
    preferred = false,
    ancestry = false,
    helper,
    job,
    fraction,
    showProgress = true,
    assign = false,
    showCoverage,
    microarrayStats,
    openViewer,
    review,
    unlist,
    manage,
    onManageError,
    toggleOrigin,
    moveFile,
    api,
    onRepairSubmitted,
    refreshLibrary,
  }: {
    group: ReadGroup<GenomeFile>;
    copy?: GenomeFile;
    person?: Person;
    preferred?: boolean;
    ancestry?: boolean;
    helper?: string;
    job?: Job;
    fraction?: number;
    showProgress?: boolean;
    assign?: boolean;
    showCoverage?: (id: string) => void;
    microarrayStats?: MicroarrayStatsRowAction;
    openViewer?: OpenViewer;
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    manage?: LibraryManage;
    onManageError?: (message: string) => void;
    toggleOrigin?: (file: GenomeFile) => void;
    moveFile?: (file: GenomeFile) => void;
    api?: JobsApi;
    onRepairSubmitted?: (id: string) => void;
    refreshLibrary?: () => void;
  } = $props();

  const file = $derived(group.files[0]);
  const kindIcon = $derived(fileTagIcon(file.tag));
  const fileCategory = $derived(classifyStorageCategory(file));
  const related = $derived(copy ? [...group.files, copy] : group.files);
  const onlineOnlyMessage = $derived(onlineOnlyReason(related));
  const onlineOnly = $derived(onlineOnlyMessage !== undefined);
  const transfers = $derived(
    related.flatMap((item) =>
      item.status !== "being_made" && item.status !== "online_only" && /^[a-f0-9]{64}$/.test(item.id)
        ? [{ name: item.name, target: `library/${item.id}`, size: item.size_gb * 1e9 }]
        : []
    )
  );
  const pending = $derived(related.some(({ status }) => status === "being_made"));
  const building = $derived(pending && job && active(job));
  const progressClaims = getProgressClaims();
  $effect(() => (building && showProgress && job ? progressClaims.claim(job.id) : undefined));
  const issue = $derived(related.map(fileIssue).find(Boolean));
  const referenceWarning = $derived.by(() => {
    const missing = related.find((candidate) => referenceIssue(candidate));
    if (!missing) return undefined;
    const status = referenceIssue(missing);
    return missing.ref ? `${missing.ref}: ${status}` : status;
  });
  const assigned = $derived(assign && group.files.find((candidate) => candidate.selection));
  const folder = $derived(sourceFolder(file));
  const unverified = $derived(related.some(fileUnverified));
  const status = $derived(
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
  const reason = $derived(
    building
      ? !showProgress
        ? undefined
        : job?.cancel_requested
          ? jobsText.stopping
          : job?.status === "queued"
            ? text.queued
            : fraction === undefined
              ? undefined
              : percent(fraction)
      : issue !== undefined && issue !== text.needsFix
        ? issue
        : (onlineOnlyMessage ?? referenceWarning)
  );
  const coverage = $derived.by(() => {
    if (!isAlignment(file) || file.status === "being_made" || file.status === "online_only") return "";
    const depth = coverageDepth(file);
    const mapped = file.coverage?.mapped_pct;
    return [
      depth && message("next.coverage.sourceMean", { depth }),
      mapped !== undefined && message("next.coverage.sourceMapped", { percent: formatPercent(mapped) }),
    ]
      .filter(Boolean)
      .join(" · ");
  });
  const metadata = $derived(
    [
      buildReference(file),
      bytes(group.files.reduce((size, member) => size + member.size_gb, 0) * 1e9),
      file.caller && message("next.files.caller", { caller: file.caller }),
      file.kit,
      group.files.length > 1 && message("next.files.paired"),
      copy && copy.status === "ready" && !openViewer && text.compressedCopy,
    ]
      .filter(Boolean)
      .join(" · ")
  );
  const canCalcMicroarrayStats = $derived(
    Boolean(microarrayStats && canCalculateMicroarrayStats(file, installed, remote()) && !pending && !onlineOnly)
  );
  const chipScopeKey = $derived(
    canCalcMicroarrayStats && microarrayStats ? microarrayStats.scopeKey(file, person) : ""
  );
  const chipCalcState = $derived(
    canCalcMicroarrayStats && microarrayStats && chipScopeKey
      ? microarrayStats.calc.stateFor("microarray/identify", chipScopeKey, file.path)
      : undefined
  );
  const chipLatestJob = $derived(canCalcMicroarrayStats ? microarrayStats?.latestJob?.(file) : undefined);
  const chipSummary = $derived(chipLatestJob ? extractMicroarrayStatsSummary(chipLatestJob) : undefined);
  const chipOptionsHref = $derived(toolTaskHref("chip-info", { person, file }));
  const chipShowProgress = $derived(
    !microarrayStats?.showProgressFor || microarrayStats.showProgressFor(file, chipCalcState?.job)
  );
  const staleVerifyRepair = $derived(!pending && !onlineOnly ? verifyIndexRepair(file) : undefined);
  const staleRebuildRepair = $derived(!pending && !onlineOnly ? staleIndexRebuildRepair(file) : undefined);
  const canQuickVerify = $derived(Boolean(installed && !remote() && staleVerifyRepair));
  const staleRepairOrigin = $derived(
    person ? { surface: "library" as const, people: [person.name] } : { surface: "library" as const }
  );
  let verifyFailure = $state("");
  let verifyNote = $state("");
  let verifyTrackedKey = "";

  $effect(() => {
    const nextKey = `${file.id}:${file.readiness?.index ?? ""}:${file.generation ?? ""}`;
    if (nextKey !== verifyTrackedKey) {
      verifyTrackedKey = nextKey;
      verifyFailure = "";
      verifyNote = "";
    }
  });

  function handleStaleVerified(outcome: VerifyRepairOutcome) {
    verifyFailure = "";
    if (outcome.refreshed === false) {
      verifyNote = outcome.note || message("next.library.repair.verifyReadonly");
    } else {
      verifyNote = "";
    }
    refreshLibrary?.();
  }

  function handleStaleVerifyCancelled() {
    verifyFailure = "";
  }

  function handleStaleVerifyFailed(detail?: string) {
    verifyNote = "";
    verifyFailure = detail || message("next.library.repair.verifyFailed");
  }

  function launchMicroarrayStats() {
    if (!microarrayStats || !chipScopeKey || !file.path) return;
    microarrayStats.onSelect?.(file.id);
    void microarrayStats.calc.launch("microarray/identify", chipScopeKey, file.path, {
      expectedPersonId: microarrayStats.expectedPersonId?.(person),
      origin: microarrayStats.origin(person),
    });
  }

  function boundMicroarrayCallbacks(boundScopeKey: string, boundSource: string | undefined) {
    const stats = microarrayStats;
    const launchPerson = person;
    const expectedPersonId = stats?.expectedPersonId?.(launchPerson);
    const origin = stats?.origin(launchPerson);
    return {
      onStarted: (id: string) => {
        if (!boundScopeKey) return;
        stats?.calc.trackSubmitted("microarray/identify", boundScopeKey, id, boundSource);
      },
      onRetry: (onlineOnlyApproval?: OnlineOnlyApproval) => {
        if (!boundScopeKey || !boundSource) return;
        void stats?.calc.launch("microarray/identify", boundScopeKey, boundSource, {
          onlineOnly: onlineOnlyApproval,
          expectedPersonId,
          origin,
        });
      },
    };
  }
</script>

{#snippet libraryMenu(close: () => void)}
  {#if unlist}
    <FileMenuItems
      files={related}
      {person}
      {manage}
      {onManageError}
      {review}
      {unlist}
      {toggleOrigin}
      {moveFile}
      onAct={(callback: () => void) => {
        close();
        callback();
      }}
      onDone={close}
    />
  {/if}
{/snippet}

<div class="file-row">
  <div class="file-head">
    <div class="file-name-group">
      {#if kindIcon}<WgseIcon name={kindIcon} size={16} class="file-kind-icon" aria-hidden="true" />{/if}
      <a class="file-title-link" href={fileHref(person, file)}><bdi class="filename">{group.name}</bdi></a>
    </div>
    <div class="file-status">
      <Status tone={status}>{statusLabel}</Status>
      {#if reason}<small>{reason}</small>{/if}
      {#if building && showProgress}<progress aria-label={text.progress(file.name)} max="1" value={fraction}
        ></progress>{/if}
    </div>
  </div>
  <div class="file-sub">
    <div class="file-meta-stack">
      <div class="file-facts-row">
        <div class="file-badges">
          <span class="tag" data-category={fileCategory}>
            {#if file.tag === "CRAM"}<TermLink term="cram" />{:else if file.tag === "BAM"}<TermLink
                term="bam"
              />{:else if file.tag === "FASTQ"}<TermLink term="fastq" />{:else if file.tag === "VCF"}<TermLink
                term="vcf"
              />{:else if file.tag === "gVCF"}<TermLink term="gvcf" />{:else if file.tag === "BCF"}<TermLink
                term="bcf"
              />{:else if file.tag === "RAW"}<TermLink term="chip">MICROARRAY</TermLink>{:else}{file.tag === "unknown"
                ? text.unknown
                : file.tag}{/if}
          </span>
          <FileOriginBadges {file} primary={group.files.every((item) => item.primary)} />
        </div>
        {#if metadata || coverage}
          <div class="file-metadata">
            <span>{metadata}</span>
            {#if coverage}
              <span class="file-metric">
                <span aria-hidden="true"> · </span>
                {#if showCoverage}
                  <button
                    type="button"
                    class="coverage-link"
                    aria-controls="person-coverage"
                    onclick={() => showCoverage?.(file.id)}
                  >
                    {coverage}
                  </button>
                {:else}{coverage}{/if}
              </span>
            {/if}
          </div>
        {/if}
        {#if folder}
          <small class="file-folder"><bdi>{folder}</bdi></small>
        {/if}
      </div>
      {#if preferred || helper}
        <p class="file-helper">{preferred ? message("next.intake.preferredSource") : helper}</p>
      {/if}
    </div>
    <div class="file-actions">
      {#if !remote() && person && ancestry && !issue && !pending && !onlineOnly}
        <a class="ui-button" data-size="small" href={taskHref("haplogroups", { person, file })}>
          {message(file.tag === "RAW" ? "next.files.estimateProportions" : "next.files.useForAncestry")}
        </a>
      {/if}
      {#if showCoverage && !coverage && isAlignment(file) && file.status !== "being_made" && !onlineOnly}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          aria-controls="person-coverage"
          onclick={() => showCoverage?.(file.id)}
        >
          <WgseIcon name="coverage" size={16} aria-hidden="true" />{message("next.coverage.sourceUnmeasured")}
        </button>
      {/if}
      {#if canCalcMicroarrayStats && file.path}
        {#if chipLatestJob}
          <a class="ui-button" data-size="small" href={jobHref(chipLatestJob.id)}>
            {chipSummary?.htmlOutput
              ? message("next.microarrayStats.openReport")
              : message("next.microarrayStats.openResult")}
          </a>
        {/if}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          disabled={chipCalcState?.busy}
          onclick={launchMicroarrayStats}
        >
          {chipCalcState?.starting
            ? message("next.ui.guided.guidedRun.starting")
            : chipLatestJob
              ? message("next.personCalc.recalculate")
              : message("next.microarrayStats.calculate")}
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
      {#if assigned && unlist}
        <a class="ui-button" data-size="small" href={assignHref(assigned)}>
          <WgseIcon name="person-genome" size={16} aria-hidden="true" />{text.choosePerson}
        </a>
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
          menuLabel={text.fileActions(group.name)}
          extraMenu={unlist ? libraryMenu : undefined}
        />
      {:else if unlist}
        <FileActions
          files={related}
          label={group.name}
          {person}
          {manage}
          {onManageError}
          {review}
          {unlist}
          {toggleOrigin}
          {moveFile}
        />
      {/if}
    </div>
  </div>
  {#if canQuickVerify && staleVerifyRepair}
    <div class="file-stale-repair">
      {#if verifyFailure}
        <FailureNotice inline announce="alert" diagnostic={{ message: verifyFailure }} />
      {:else if verifyNote}
        <p class="file-stale-status" role="status">{verifyNote}</p>
      {:else}
        <p class="file-stale-hint">{message("next.library.repair.staleIndexHint")}</p>
      {/if}
      <div class="file-stale-actions">
        {#if !verifyFailure}
          <InlineRepairAction
            repair={staleVerifyRepair}
            {api}
            origin={staleRepairOrigin}
            primary
            onSubmitted={onRepairSubmitted}
            onVerified={handleStaleVerified}
            onCancelled={handleStaleVerifyCancelled}
            onFailed={handleStaleVerifyFailed}
          />
        {/if}
        {#if staleRebuildRepair}
          <InlineRepairAction
            repair={staleRebuildRepair}
            code="index_stale"
            {api}
            origin={staleRepairOrigin}
            primary={Boolean(verifyFailure)}
            onSubmitted={onRepairSubmitted}
            onRepaired={refreshLibrary}
          />
        {/if}
      </div>
    </div>
  {/if}
  {#if canCalcMicroarrayStats && chipCalcState && (chipCalcState.starting || chipCalcState.jobId || chipCalcState.error)}
    {@const handlers = boundMicroarrayCallbacks(chipScopeKey, file.path)}
    {#key `${chipScopeKey}:microarray/identify:${file.id}:${file.path ?? ""}`}
      <PersonCalcStatus
        op="microarray/identify"
        starting={chipCalcState.starting}
        job={chipCalcState.job}
        jobId={chipCalcState.jobId}
        progress={chipCalcState.progress}
        error={chipCalcState.error}
        optionsHref={chipOptionsHref}
        compact
        showProgress={chipShowProgress}
        api={microarrayStats?.api}
        onStarted={handlers.onStarted}
        onRetry={handlers.onRetry}
        onRepairSubmitted={microarrayStats?.onSubmitted}
      />
    {/key}
  {/if}
</div>

<style>
  .file-row {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3) var(--sp-4);
    min-inline-size: 0;
  }
  .file-head {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--sp-1) var(--sp-3);
    min-inline-size: 0;
  }
  .file-name-group {
    display: flex;
    align-items: center;
    gap: var(--sp-2);
    flex: 1 1 16rem;
    min-inline-size: 0;
  }
  .file-name-group :global(.file-kind-icon) {
    flex: none;
    color: var(--c-text-2);
  }
  .file-name-group .file-title-link {
    flex: 1 1 auto;
    min-inline-size: 0;
    display: block;
    color: var(--c-text);
    text-decoration: none;
  }
  .file-name-group .file-title-link:hover,
  .file-name-group .file-title-link:focus-visible {
    color: var(--c-primary);
    text-decoration: underline;
    text-underline-offset: 0.18em;
  }
  .file-name-group .filename {
    display: block;
    min-inline-size: 0;
    color: inherit;
    font-family: var(--font-mono);
    font-size: var(--fs-sm);
    font-weight: 600;
    line-height: 1.4;
    letter-spacing: -0.01em;
    overflow-wrap: anywhere;
  }
  .file-status {
    display: grid;
    justify-items: end;
    flex: 0 1 auto;
    margin-inline-start: auto;
    font-size: var(--fs-xs);
    font-weight: 500;
    text-align: end;
    overflow-wrap: anywhere;
  }
  .file-status :global(.status) {
    white-space: nowrap;
  }
  .file-status small {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 400;
  }
  .file-sub {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-2) var(--sp-4);
    min-inline-size: 0;
  }
  .file-meta-stack {
    display: grid;
    gap: var(--sp-1);
    flex: 1 1 16rem;
    min-inline-size: 0;
  }
  .file-facts-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-1) var(--sp-2);
    min-inline-size: 0;
  }
  .file-badges {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .file-badges .tag {
    flex: none;
  }
  .file-metadata,
  .file-folder,
  .file-helper {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    line-height: 1.4;
    margin: 0;
    overflow-wrap: anywhere;
  }
  .file-metadata {
    font-variant-numeric: tabular-nums;
  }
  .file-folder {
    display: inline-flex;
    align-items: center;
    padding: 1px 6px;
    border-radius: var(--r-xs);
    background: var(--c-surface-2);
    color: var(--c-text-3);
    font-family: var(--font-mono);
    font-size: var(--fs-2xs);
  }
  .file-metric {
    display: inline-block;
  }
  .coverage-link {
    min-block-size: 22px;
    border: 0;
    padding: 0;
    background: transparent;
    color: var(--c-primary);
    font: inherit;
    text-align: start;
    text-decoration: underline;
    text-underline-offset: 0.18em;
    cursor: pointer;
  }
  .coverage-link:hover {
    color: var(--c-primary-hover);
  }
  .file-helper {
    color: var(--c-text-3);
  }
  .file-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
    gap: 6px;
    margin-inline-start: auto;
    min-inline-size: 0;
  }
  .file-actions:empty {
    display: none;
  }
  .file-stale-repair {
    display: grid;
    gap: var(--sp-2);
    padding-block-start: var(--sp-2);
    border-top: 1px dashed var(--c-border);
  }
  .file-stale-hint,
  .file-stale-status {
    margin: 0;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    line-height: 1.4;
  }
  .file-stale-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  progress {
    inline-size: 6rem;
    block-size: var(--sp-1);
    margin-block-start: var(--sp-1);
  }
  @media (max-width: 600px) {
    .file-row {
      position: relative;
      padding: var(--sp-3);
    }
    .file-name-group {
      flex-basis: 12rem;
    }
    .file-status {
      justify-items: start;
      margin-inline-start: 0;
      text-align: start;
    }
    .file-actions {
      justify-content: flex-start;
      margin-inline-start: 0;
      inline-size: 100%;
    }
    .file-row :global(.file-overflow) {
      position: static;
    }
    .file-row :global(.file-overflow-menu) {
      inset-block-start: calc(100% - var(--sp-2));
      inset-inline-end: var(--sp-3);
      max-inline-size: min(16rem, calc(100% - 2 * var(--sp-3)));
    }
  }
  @media (max-width: 800px), (pointer: coarse) {
    .coverage-link {
      min-block-size: var(--touch-target);
    }
  }
</style>
