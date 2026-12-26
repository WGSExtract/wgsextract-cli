<script lang="ts">
  import { message } from "../locale.ts";
  import { stageLabel, type Step } from "./details.ts";
  import { percent } from "./format.ts";

  let {
    steps,
    title,
    activeStep,
    value,
    showTrack = true,
  }: {
    steps: readonly Step[];
    title: string;
    activeStep?: string;
    value?: number;
    showTrack?: boolean;
  } = $props();
  const labels = $derived({
    planned: message("next.jobs.step.planned"),
    running: message("next.jobs.step.running"),
    skipped: message("next.jobs.step.skipped"),
    succeeded: message("next.jobs.step.succeeded"),
    failed: message("next.jobs.step.failed"),
  });
  const stepLabels = $derived(
    new Map([
      ["align", message("next.jobs.step.align")],
      ["index", message("next.jobs.step.index")],
      ["sort", message("next.jobs.step.sort")],
      ["extract", message("next.jobs.step.extract")],
    ])
  );
</script>

<ol class="step-timeline" aria-label={message("next.jobs.step.reported", { title })} role="list">
  {#each steps as step (step.name)}
    {@const label = stepLabels.get(step.name) ?? stageLabel(step.name)}
    <li data-status={step.status}>
      <span class="step-label">
        <strong>{label}</strong> <span>· {labels[step.status]}</span>
        {#if step.name === activeStep && value !== undefined}
          · {percent(value)}{/if}
      </span>
      {#if step.name === activeStep && value !== undefined}
        <progress aria-label={message("next.jobs.step.progress", { step: label })} max="1" {value}></progress>
      {:else if showTrack}
        <span class="step-track" aria-hidden="true"></span>
      {/if}
    </li>
  {/each}
</ol>

<style>
  .step-timeline {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 7.5rem), 1fr));
    gap: 4px;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  li {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    min-width: 0;
  }
  .step-label {
    display: block;
    min-height: 1.45em;
  }
  .step-track {
    display: block;
    height: 5px;
    margin-top: 4px;
    border-radius: var(--r-pill);
    background: var(--c-surface-3);
  }
  li:is([data-status="succeeded"], [data-status="skipped"]) .step-track {
    background: var(--c-text-2);
  }
  li[data-status="failed"] .step-track {
    background: var(--c-danger);
  }
</style>
