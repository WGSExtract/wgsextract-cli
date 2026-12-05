<script lang="ts">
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
  const labels = {
    planned: "Planned",
    running: "Started",
    skipped: "Skipped",
    succeeded: "Done",
    failed: "Failed",
  };
  const stepLabels = new Map([
    ["align", "Align reads"],
    ["index", "Index alignment"],
    ["sort", "Sort alignment"],
    ["extract", "Extract reads"],
  ]);
</script>

<ol class="step-timeline" aria-label={`Reported steps for ${title}`} role="list">
  {#each steps as step (step.name)}
    {@const label = stepLabels.get(step.name) ?? stageLabel(step.name)}
    <li data-status={step.status}>
      <span class="step-label">
        <strong>{label}</strong> <span>· {labels[step.status]}</span>
        {#if step.name === activeStep && value !== undefined}
          · {percent(value)}{/if}
      </span>
      {#if step.name === activeStep && value !== undefined}
        <progress aria-label={`Progress for ${label}`} max="1" {value}></progress>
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
