<script lang="ts">
  import type { RepairContext } from "../../tools/context.ts";
  import OnlineOnlyDialog from "../../components/OnlineOnlyDialog.svelte";
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import { fraction, type Job, type JobsApi, type OnlineOnlyApproval, type Progress } from "../../jobs/api.ts";
  import { jobHref, percent } from "../../jobs/format.ts";
  import { getProgressClaims } from "../../jobs/progress-claims.svelte.ts";
  import { jobsText } from "../../jobs/text.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import InlineRepairAction from "../../tools/InlineRepairAction.svelte";
  import { canInlineRepair, isInPlaceRepair } from "../../tools/inline-repair.ts";
  import PublicDataPrompt from "../../tools/PublicDataPrompt.svelte";
  import type { PersonCalcLaunchError, PersonCalcOp } from "./person-calc.ts";

  let {
    op,
    repairContext,
    starting = false,
    job,
    jobId,
    progress,
    error,
    optionsHref,
    compact = false,
    showProgress = true,
    api,
    onStarted,
    onRetry,
    onRepairSubmitted,
  }: {
    op: PersonCalcOp;
    repairContext?: RepairContext;
    starting?: boolean;
    job?: Job;
    jobId?: string;
    progress?: Progress;
    error?: PersonCalcLaunchError;
    optionsHref?: string;
    compact?: boolean;
    showProgress?: boolean;
    api?: JobsApi;
    onStarted?: (id: string) => void;
    onRetry?: (onlineOnly?: OnlineOnlyApproval) => void;
    onRepairSubmitted?: (id: string) => void;
  } = $props();

  let onlineDialog = $state<HTMLDialogElement>();
  const progressClaims = getProgressClaims();
  const activeId = $derived(job?.id ?? jobId);
  const running = $derived(job ? job.status === "running" && !job.cancel_requested : false);
  const claimedId = $derived(showProgress && running && job ? job.id : undefined);
  $effect(() => (claimedId ? progressClaims.claim(claimedId) : undefined));

  const pct = $derived(progress?.fraction_scope === "step" ? undefined : fraction(progress));
  const inlineRepair = $derived(
    error?.diagnostic?.repair && canInlineRepair(error.diagnostic.repair, op) ? error.diagnostic.repair : undefined
  );
  const statusText = $derived.by(() => {
    if (starting) return message("next.ui.guided.guidedRun.starting");
    if (job?.cancel_requested && job.status === "running") return jobsText.stopping;
    if (job?.status === "queued") return message("next.personCalc.queued");
    if (pct !== undefined) return message("next.personCalc.calculatingProgress", { percent: percent(pct) });
    return message("next.personCalc.calculating");
  });
</script>

{#if starting || activeId}
  {#if showProgress}
    <div class="calc-status" class:compact role="status">
      <span class="calc-status-line">
        <span>{statusText}</span>
        {#if activeId}
          <a href={jobHref(activeId)}>{message("next.context.viewJob")}</a>
        {/if}
      </span>
      {#if running}
        <progress aria-label={text.jobProgress} max="1" value={pct}></progress>
      {/if}
    </div>
  {:else if activeId}
    <div class="calc-status" class:compact>
      <span class="calc-status-line">
        <a href={jobHref(activeId)}>{message("next.context.viewJob")}</a>
      </span>
    </div>
  {/if}
{:else if error}
  <div class="calc-error" class:compact>
    {#key `${op}:${String(error.params?.input ?? error.params?.vcf_input ?? "")}:${error.diagnostic?.code ?? ""}`}
      <FailureNotice
        diagnostic={error.diagnostic}
        {repairContext}
        {op}
        fallback={error.fallback}
        inline
        announce="alert"
        onFolderAllowed={() => onRetry?.()}
      >
        {#snippet actions()}
          {#if error.download}
            <PublicDataPrompt
              target={error.download}
              params={error.params}
              origin={error.origin}
              {api}
              diagnostics={error.diagnostics}
              primary
              {onStarted}
              onDownloaded={() => onRetry?.()}
            />
          {/if}
          {#if error.onlineOnly && onRetry}
            <button
              type="button"
              class="ui-button"
              data-size="small"
              data-kind="primary"
              onclick={() => onlineDialog?.showModal()}
            >
              {text.downloadAndContinue}
            </button>
          {/if}
          {#if inlineRepair}
            <InlineRepairAction
              repair={inlineRepair}
              code={error.diagnostic?.code}
              {api}
              origin={error.origin}
              primary={!error.download && !error.onlineOnly}
              onSubmitted={onRepairSubmitted}
              onRepaired={isInPlaceRepair(inlineRepair) ? () => onRetry?.() : undefined}
            />
          {/if}
          {#if error.needsReferenceData}
            <a class="ui-button" data-size="small" href="/next/references/data">
              {message("next.shell.references")}
            </a>
          {/if}
          {#if error.uncertain}
            <a class="ui-button" data-size="small" href="/next/jobs">
              {message("next.ui.guided.guidedRun.open-jobs")}
            </a>
          {/if}
          {#if optionsHref}
            <a class="ui-button" data-size="small" href={optionsHref}>
              {message("next.personCalc.options")}
            </a>
          {/if}
        {/snippet}
      </FailureNotice>
      {#if error.onlineOnly && onRetry}
        {@const approvalDigest = error.onlineOnly.digest}
        <OnlineOnlyDialog
          bind:dialog={onlineDialog}
          name={error.onlineOnly.name}
          references={error.onlineOnly.references}
          changed={error.onlineOnly.changed}
          confirm={() => onRetry({ digest: approvalDigest })}
        />
      {/if}
    {/key}
  </div>
{/if}

<style>
  .calc-status {
    display: grid;
    gap: var(--sp-1);
    inline-size: 100%;
    min-inline-size: 0;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  .calc-status-line {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--sp-1) var(--sp-2);
  }
  .calc-status-line > span {
    font-weight: 550;
    color: var(--c-text);
  }
  .calc-status a {
    color: var(--c-primary);
    font-weight: 550;
    text-decoration: none;
  }
  .calc-status a:hover {
    text-decoration: underline;
  }
  .calc-status progress {
    inline-size: 100%;
    max-inline-size: none;
    block-size: 6px;
  }
  .calc-status.compact {
    margin-block-start: var(--sp-1);
  }
  .calc-status.compact progress {
    inline-size: 100%;
    min-inline-size: min(100%, 96px);
    max-inline-size: 100%;
  }
  .calc-error {
    min-inline-size: 0;
  }
  .calc-error.compact {
    margin-block-start: var(--sp-2);
  }
</style>
