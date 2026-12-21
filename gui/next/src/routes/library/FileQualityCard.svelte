<script lang="ts">
  import SexValue from "../../components/SexValue.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { formatNumber, message } from "../../locale.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import type { Params } from "../../tools/schema.ts";
  import {
    canLaunchQualityCard,
    extractCfastaInfoSummary,
    extractFastqcSummary,
    extractVcfQcSummary,
    latestSavedJobForOp,
    qualityCardExtraParams,
    type QualityCardKind,
  } from "./file-detail.ts";
  import { onlineOnlyReason } from "./model.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";

  let {
    kind,
    file,
    primaryFile,
    mate,
    person,
    results = [],
    loading = false,
    installed = false,
    calc,
    api,
    onSubmitted,
  }: {
    kind: QualityCardKind;
    file: GenomeFile;
    primaryFile?: GenomeFile;
    mate?: GenomeFile;
    person?: Person;
    results?: SavedResult[];
    loading?: boolean;
    installed?: boolean;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
  } = $props();

  const { remote } = desktopLocation();
  const inputFile = $derived(primaryFile ?? file);
  const op = $derived(kind === "fastqc" ? "qc/fastqc" : kind === "vcf" ? "qc/vcf" : "inspect");
  const sectionId = $derived(
    kind === "fastqc"
      ? "file-fastq-qc"
      : kind === "vcf"
        ? "file-vcf-qc"
        : kind === "hfasta"
          ? "file-hfasta-info"
          : "file-cfasta-info"
  );
  const headingId = $derived(`${sectionId}-heading`);
  const sectionTitle = $derived(
    kind === "fastqc"
      ? message("next.fileDetail.fastqQcSection")
      : kind === "vcf"
        ? message("next.fileDetail.vcfQcSection")
        : kind === "hfasta"
          ? message("next.fileDetail.hfastaSection")
          : message("next.fileDetail.cfastaSection")
  );
  const primaryActionLabel = $derived(
    kind === "fastqc"
      ? message("next.fileDetail.checkFastqc")
      : kind === "vcf"
        ? message("next.fileDetail.checkVcfStats")
        : message("next.fileOrigin.inspectAction")
  );
  const rerunActionLabel = $derived(
    kind === "cfasta" || kind === "hfasta"
      ? message("next.fileOrigin.reinspect")
      : message("next.personCalc.recalculate")
  );
  const optionsHref = $derived(
    kind === "fastqc"
      ? toolTaskHref("read-quality", { person, file: inputFile, op: "qc/fastqc" })
      : kind === "vcf"
        ? toolTaskHref("vcf-quality", { person, file: inputFile, op: "qc/vcf" })
        : toolTaskHref("file-info", { person, file: inputFile, op: "inspect" })
  );
  const promptText = $derived(
    kind === "fastqc"
      ? message("next.fileDetail.fastqQcPrompt")
      : kind === "vcf"
        ? message("next.fileDetail.vcfQcPrompt")
        : kind === "hfasta"
          ? message("next.fileDetail.hfastaPrompt")
          : message("next.fileDetail.cfastaPrompt")
  );
  const remotePromptText = $derived(
    kind === "fastqc"
      ? message("next.fileDetail.fastqQcRemotePrompt")
      : kind === "vcf"
        ? message("next.fileDetail.vcfQcRemotePrompt")
        : kind === "hfasta"
          ? message("next.fileDetail.hfastaRemotePrompt")
          : message("next.fileDetail.cfastaRemotePrompt")
  );

  const latestJob = $derived(latestSavedJobForOp(results, op));
  const checkFiles = $derived(kind === "fastqc" && mate ? [inputFile, mate] : [inputFile]);
  const onlineOnlyMessage = $derived(onlineOnlyReason(checkFiles));
  const canLaunch = $derived(
    Boolean(
      calc &&
      canLaunchQualityCard({
        kind,
        file,
        inputFile,
        mate,
        installed,
        remote: remote(),
      })
    )
  );
  const extraParams = $derived<Params | undefined>(qualityCardExtraParams(kind, mate));
  const scopeKey = $derived(`${person?.id ?? "unassigned"}:${inputFile.id}`);
  const calcState = $derived(calc ? calc.stateFor(op, scopeKey, inputFile.path) : undefined);

  const reportInfo = $derived.by(() => {
    if (!latestJob) return { facts: [] as readonly (readonly [string, string])[], hasReport: false };
    const rows: [string, string, boolean?][] = [];
    if (kind === "fastqc") {
      const summary = extractFastqcSummary(latestJob, file.path ?? file.location);
      if (summary.totalSequences !== undefined) {
        rows.push([message("next.fileDetail.fastqQcReads"), formatNumber(summary.totalSequences)]);
      }
      if (summary.pass !== undefined && summary.warn !== undefined && summary.fail !== undefined) {
        rows.push([
          message("next.fileDetail.fastqQcModules"),
          message("next.fileDetail.fastqQcModulesValue", {
            pass: formatNumber(summary.pass),
            warn: formatNumber(summary.warn),
            fail: formatNumber(summary.fail),
          }),
        ]);
      }
      return { facts: rows, hasReport: summary.hasReport };
    }
    if (kind === "vcf") {
      const summary = extractVcfQcSummary(latestJob);
      if (summary.samples !== undefined) {
        rows.push([message("next.fileDetail.vcfQcSamples"), formatNumber(summary.samples)]);
      }
      if (summary.variants !== undefined) {
        rows.push([message("next.fileDetail.vcfQcVariants"), formatNumber(summary.variants)]);
      }
      if (summary.snps !== undefined) {
        rows.push([message("next.fileDetail.vcfQcSnps"), formatNumber(summary.snps)]);
      }
      if (summary.indels !== undefined) {
        rows.push([message("next.fileDetail.vcfQcIndels"), formatNumber(summary.indels)]);
      }
      if (summary.tstv !== undefined) {
        rows.push([
          message("next.fileDetail.vcfQcTstv"),
          formatNumber(summary.tstv, { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
        ]);
      }
      return { facts: rows, hasReport: summary.hasReport };
    }
    const summary = extractCfastaInfoSummary(latestJob);
    if (summary.build) rows.push([message("next.microarrayStats.build"), summary.build]);
    if (summary.contigs !== undefined) {
      rows.push([message("next.fileDetail.cfastaContigs"), formatNumber(summary.contigs)]);
    }
    if (summary.totalBases !== undefined) {
      rows.push([message("next.fileDetail.cfastaTotalBases"), formatNumber(summary.totalBases)]);
    }
    if (summary.calledBases !== undefined) {
      rows.push([message("next.fileDetail.cfastaCalledBases"), formatNumber(summary.calledBases)]);
    }
    if (kind === "hfasta" && summary.unreadBases !== undefined) {
      rows.push([message("next.fileDetail.hfastaUnreadBases"), formatNumber(summary.unreadBases)]);
    }
    if (kind === "cfasta" && summary.hetSnvs !== undefined) {
      rows.push([message("next.fileDetail.cfastaHetSnvs"), formatNumber(summary.hetSnvs)]);
    }
    if (summary.sex) rows.push([message("next.microarrayStats.sex"), summary.sex, true]);
    if (summary.indexState) rows.push([message("next.fileDetail.cfastaIndexState"), summary.indexState]);
    if (summary.integrityIssues !== undefined && summary.integrityIssues > 0) {
      rows.push([message("next.fileDetail.cfastaIntegrityIssues"), formatNumber(summary.integrityIssues)]);
    }
    return { facts: rows, hasReport: summary.hasReport };
  });

  function launchNow() {
    if (!inputFile.path) return;
    void calc?.launch(op, scopeKey, inputFile.path, { extraParams });
  }

  function boundCallbacks(boundScopeKey: string, boundSource: string | undefined) {
    const launchPersonId = person?.id;
    const launchPersonName = person?.name;
    const boundExtra = extraParams;
    return {
      onStarted: (id: string) => calc?.trackSubmitted(op, boundScopeKey, id, boundSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!boundSource) return;
        void calc?.launch(op, boundScopeKey, boundSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: launchPersonName ? { surface: "person", people: [launchPersonName] } : { surface: "library" },
          extraParams: boundExtra,
        });
      },
    };
  }
</script>

<section class="person-section" id={sectionId} aria-labelledby={headingId}>
  <div class="person-section-head">
    <h2 id={headingId}>{sectionTitle}</h2>
  </div>
  <div class="sheet sheet-pad quality-card">
    <div class="quality-actions">
      {#if canLaunch && inputFile.path}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          data-kind={latestJob ? undefined : "primary"}
          disabled={calcState?.busy}
          onclick={launchNow}
        >
          {calcState?.starting
            ? message("next.ui.guided.guidedRun.starting")
            : latestJob
              ? rerunActionLabel
              : primaryActionLabel}
        </button>
        <a class="ui-button" data-size="small" href={optionsHref}>
          {message("next.personCalc.options")}
        </a>
      {:else if !remote() && file.status !== "online_only"}
        <a class="ui-button" data-size="small" href={optionsHref}>
          {message("next.personCalc.options")}
        </a>
      {/if}
      {#if latestJob}
        <a class="ui-button" data-kind="primary" data-size="small" href={jobHref(latestJob.id)}>
          {reportInfo.hasReport
            ? message("next.microarrayStats.openReport")
            : message("next.microarrayStats.openResult")}
        </a>
      {/if}
    </div>
    {#if onlineOnlyMessage}
      <p>{onlineOnlyMessage}</p>
    {/if}
    {#if calcState && (calcState.starting || calcState.jobId || calcState.error)}
      {@const handlers = boundCallbacks(scopeKey, inputFile.path)}
      {#key `${person?.id ?? "unassigned"}:${op}:${inputFile.id}:${inputFile.path ?? ""}`}
        <PersonCalcStatus
          {op}
          starting={calcState.starting}
          job={calcState.job}
          jobId={calcState.jobId}
          progress={calcState.progress}
          error={calcState.error}
          optionsHref={remote() || file.status === "online_only" ? optionsHref : undefined}
          {api}
          onStarted={handlers.onStarted}
          onRetry={handlers.onRetry}
          onRepairSubmitted={onSubmitted}
        />
      {/key}
    {/if}
    {#if reportInfo.facts.length}
      <dl class="quality-facts">
        {#each reportInfo.facts as [label, value, isSex] (label)}
          <div>
            <dt>{label}</dt>
            <dd>
              {#if isSex}<SexValue {value} />{:else}{value}{/if}
            </dd>
          </div>
        {/each}
      </dl>
    {:else if remote()}
      <p>{remotePromptText}</p>
    {:else if !latestJob && !onlineOnlyMessage && !loading}
      <p>{promptText}</p>
    {/if}
  </div>
</section>

<style>
  .quality-card {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-width: 0;
  }
  .quality-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .quality-facts {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    margin: 0;
  }
  .quality-facts > div {
    flex: 1 1 max-content;
    min-inline-size: 0;
    max-inline-size: 100%;
  }
  dt {
    color: var(--c-text-2);
    font-size: 12px;
  }
  dd {
    margin: 2px 0 0;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
