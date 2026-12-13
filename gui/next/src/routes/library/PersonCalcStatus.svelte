<script lang="ts">
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import { fraction, type Job, type Progress } from "../../jobs/api.ts";
  import { jobHref, percent } from "../../jobs/format.ts";
  import { getProgressClaims } from "../../jobs/progress-claims.svelte.ts";
  import { jobsText } from "../../jobs/text.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import type { PersonCalcLaunchError, PersonCalcOp } from "./person-calc.ts";

  let {
    op,
    starting = false,
    job,
    jobId,
    progress,
    error,
    optionsHref,
    compact = false,
  }: {
    op: PersonCalcOp;
    starting?: boolean;
    job?: Job;
    jobId?: string;
    progress?: Progress;
    error?: PersonCalcLaunchError;
    optionsHref?: string;
    compact?: boolean;
  } = $props();

  const progressClaims = getProgressClaims();
  const activeId = $derived(job?.id ?? jobId);
  const running = $derived(job ? job.status === "running" && !job.cancel_requested : false);
  const claimedId = $derived(running && job ? job.id : undefined);
  $effect(() => (claimedId ? progressClaims.claim(claimedId) : undefined));

  const pct = $derived(progress?.fraction_scope === "step" ? undefined : fraction(progress));
  const statusText = $derived.by(() => {
    if (starting) return message("next.ui.guided.guidedRun.starting");
    if (job?.cancel_requested && job.status === "running") return jobsText.stopping;
    if (job?.status === "queued") return message("next.personCalc.queued");
    if (pct !== undefined) return message("next.personCalc.calculatingProgress", { percent: percent(pct) });
    return message("next.personCalc.calculating");
  });
</script>

{#if starting || activeId}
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
{:else if error}
  <div class="calc-error" class:compact>
    <FailureNotice diagnostic={error.diagnostic} {op} fallback={error.fallback} inline announce="alert">
      {#snippet actions()}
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
  </div>
{/if}

<style>
  .calc-status {
    display: grid;
    gap: var(--sp-1);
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
    inline-size: min(100%, 220px);
    block-size: 6px;
  }
  .calc-status.compact {
    margin-block-start: var(--sp-1);
  }
  .calc-error {
    min-inline-size: 0;
  }
  .calc-error.compact {
    margin-block-start: var(--sp-2);
  }
</style>
