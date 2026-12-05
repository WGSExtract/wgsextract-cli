<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
  import type { GenomeFile } from "../library.ts";
  import { type Job } from "./api.ts";
  import { numberReported } from "./details.ts";
  import { duration, time } from "./format.ts";
  import { jobsText as text, statusLabel } from "./text.ts";

  let { job, sourceName, sourceFile }: { job: Job; sourceName?: string; sourceFile?: GenomeFile } = $props();
  const calls = $derived(job.result?.metrics?.autosomal_called);
  const elapsed = $derived(
    job.started && job.finished ? (Date.parse(job.finished) - Date.parse(job.started)) / 1000 : undefined
  );
  const sourceDetails = $derived(
    sourceFile ? ` (${[sourceFile.tag, sourceFile.build].filter(Boolean).join(", ")})` : ""
  );
</script>

<section class="job-section" aria-labelledby="job-outcome">
  <h2 id="job-outcome">{text.outcome}</h2>
  <div class="sheet sheet-pad outcome">
    <dl>
      {#if typeof calls === "number" && numberReported(calls)}
        <div>
          <dt>{message("next.ui.jobs.resultOutcome.autosomal-markers-called")}</dt>
          <dd>{formatNumber(calls)}</dd>
        </div>
      {:else}
        <div>
          <dt>{message("next.ui.jobs.resultOutcome.status")}</dt>
          <dd>{statusLabel[job.status]}</dd>
        </div>
      {/if}
      {#if numberReported(elapsed)}<div>
          <dt>{message("next.ui.jobs.resultOutcome.took")}</dt>
          <dd>{duration(elapsed)}</dd>
        </div>{/if}
      {#if job.finished}<div>
          <dt>{job.status === "succeeded" ? "Made" : "Ended"}</dt>
          <dd><time datetime={job.finished}>{time(job.finished, true)}</time></dd>
        </div>{/if}
    </dl>
    {#if sourceName}
      <p>{message("next.ui.jobs.resultOutcome.made-from")} <samp>{sourceName}</samp>{sourceDetails}.</p>
    {/if}
  </div>
</section>

<style>
  .outcome {
    display: grid;
    gap: 12px;
  }
  dl {
    display: flex;
    flex-wrap: wrap;
    gap: 12px 24px;
    margin: 0;
  }
  dl > div {
    flex: 1 1 9rem;
  }
  dt,
  p {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  dd {
    margin: 2px 0 0;
    font-weight: 650;
  }
  p {
    margin: 0;
  }
</style>
