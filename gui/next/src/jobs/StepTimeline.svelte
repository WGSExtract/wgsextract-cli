<script lang="ts">
  import type { Step } from "./details.ts";

  let { steps, title }: { steps: readonly Step[]; title: string } = $props();
  const labels = {
    planned: "Planned", running: "Started", skipped: "Skipped", succeeded: "Done", failed: "Failed",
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
    <li data-status={step.status}>
      <strong>{stepLabels.get(step.name) ?? step.name}</strong> <span>· {labels[step.status]}</span>
    </li>
  {/each}
</ol>

<style>
  .step-timeline {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 10rem), 1fr));
    gap: 8px;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  li {
    border-bottom: 4px solid var(--c-border);
    padding-bottom: 4px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  li[data-status="succeeded"], li[data-status="skipped"] { border-color: var(--c-text-3); }
  li[data-status="running"] { border-color: var(--c-primary); }
  li[data-status="failed"] { border-color: var(--c-danger); }
</style>
