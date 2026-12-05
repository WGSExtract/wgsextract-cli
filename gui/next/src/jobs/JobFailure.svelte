<script lang="ts">
  import { message } from "../locale.ts";
  import StateNotice from "../components/StateNotice.svelte";
  import { repairTarget } from "../tools/context.ts";
  import type { Job } from "./api.ts";
  import { recoveryLink } from "./details.ts";
  import { explainFailure } from "./failure-advice.ts";
  import { time } from "./format.ts";
  import { jobsText as text } from "./text.ts";

  let { job, inline = false }: { job: Job; inline?: boolean } = $props();
  const diagnostic = $derived(job.result?.error ?? job.error);
  const withRepair = $derived(job.error?.repair ? job.error : diagnostic);
  const repair = $derived(withRepair?.repair && repairTarget(withRepair, job.op));
  const explanation = $derived(explainFailure(job.failure));
  const recovery = $derived(
    repair ||
      (explanation?.href && explanation.label ? { href: explanation.href, label: explanation.label } : undefined) ||
      recoveryLink(diagnostic?.code, job.error?.repair_op ?? diagnostic?.repair_op)
  );
</script>

<StateNotice
  {inline}
  kind={job.status === "interrupted" ? "interrupted" : "failed"}
  title={explanation?.title ??
    diagnostic?.message ??
    (job.status === "cancelled" ? message("next.context.downloadStopped") : text.unknownDiagnostic)}
  announce={inline ? undefined : "status"}
>
  {#snippet description()}
    {#if explanation}
      <p>{explanation.help}</p>
      {#if diagnostic?.message || diagnostic?.code}
        <details>
          <summary>{message("next.jobs.failure.technical")}</summary>
          <p>{diagnostic.message}{diagnostic.code ? ` (${diagnostic.code})` : ""}</p>
        </details>
      {/if}
    {:else}
      {#if diagnostic?.code}<code>{diagnostic.code}</code>{job.finished ? " · " : ""}{/if}
      {#if job.finished}<time datetime={job.finished}>{time(job.finished, true)}</time>{/if}
    {/if}
  {/snippet}
  {#snippet actions()}
    {#if recovery}<a class="job-button" href={recovery.href} onclick={repair?.remember}>{recovery.label}</a>{/if}
  {/snippet}
</StateNotice>
