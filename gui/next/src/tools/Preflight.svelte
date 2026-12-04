<script lang="ts">
  import { AlertTriangle, Check, ChevronRight } from "@lucide/svelte";
  import type { Capabilities, Description, Estimate } from "./api.ts";
  import { repairTarget } from "./context.ts";
  import { bytes, duration } from "./estimates.ts";

  let { plan, hardware, operation }: { plan?: Estimate; hardware?: Capabilities; operation: Description } = $props();
  const resources = $derived(plan ? [
    ["Duration", duration(plan)],
    ["CPU threads", plan.threads ?? "Unknown"],
    ["Peak memory", bytes(plan.memory_bytes)],
    ["Output space", bytes(plan.output_bytes)],
    ["Temporary space", bytes(plan.temp_bytes)],
    ["Download size", bytes(plan.download_bytes)],
  ] : []);
  const evidence = $derived(operation.params["x-certification-evidence"]);
</script>

<section class="preflight" aria-label="Before you run">
  <h3>Before you run</h3>
  {#if plan}
    <div class="sheet budget">
      <p class="status" role="status">
        {#if plan.ready}<Check size={17} aria-hidden="true" />Preflight checks passed. The job still validates its inputs when it runs.
        {:else}<AlertTriangle size={17} aria-hidden="true" />Needs attention before this job can run.{/if}
      </p>
      <dl class="resources">
        {#each resources as [label, value] (label)}<div><dt>{label}</dt><dd>{value}</dd></div>{/each}
      </dl>
      {#if plan.disk?.length}
        <h4>Space by filesystem</h4>
        <ul class="disk">
          {#each plan.disk as row, index (index)}
            <li>
              <span class="paths">{row.paths.join(" · ") || "Path unknown"}</span>
              <strong>{bytes(row.estimated_bytes)} needed · {bytes(row.available_bytes)} available</strong>
              {#if Object.keys(row.components).length}
                <small>{Object.entries(row.components).map(([key, value]) => `${key.replaceAll("_", " ")}: ${bytes(value)}`).join(" · ")}</small>
              {/if}
            </li>
          {/each}
        </ul>
      {:else}<p>Filesystem budget: unknown.</p>{/if}
      <h4>Planned steps</h4>
      {#if plan.steps.length}
        <ol>{#each plan.steps as step, index (index)}<li>{step}</li>{/each}</ol>
      {:else}<p>No steps were estimated.</p>{/if}
      {#if plan.uncertainty.length}
        <ul class="notes">{#each plan.uncertainty as note, index (index)}<li>{note}</li>{/each}</ul>
      {/if}
    </div>
    {#each plan.diagnostics as diagnostic, index (index)}
      {@const repair = repairTarget(diagnostic, operation.op)}
      <div class="notice" class:problem={diagnostic.severity === "error"}>
        <AlertTriangle size={16} aria-hidden="true" />
        <div><strong>{diagnostic.field ? `${diagnostic.field.replaceAll("_", " ")} · ` : ""}{diagnostic.severity === "error" ? "Needs attention" : "Check this"}</strong>
          <span>{diagnostic.message}</span>
          {#if repair}<a href={repair.href} onclick={repair.remember}>{repair.label}</a>{/if}
        </div>
      </div>
    {/each}
  {:else}
    <p>Check inputs, space and compute needs before starting. The check is offline and does not create a job.</p>
  {/if}
  {#if hardware}
    <p class="hardware">{hardware.architecture ?? "Unknown architecture"} · {hardware.logical_cpus ?? "Unknown"} logical CPUs · {bytes(hardware.memory_bytes)} RAM · GPU: {hardware.gpu ?? "unknown"}</p>
  {/if}
</section>
<details class="tool-disclosure">
  <summary><ChevronRight size={16} aria-hidden="true" /> Command certification evidence</summary>
  <p>{operation.command ? `Command: ${operation.command}` : `Operation: ${operation.op}`} · {operation.certification ?? operation.params["x-certification"] ?? "No certification reported"}</p>
  {#if evidence && Object.keys(evidence).length}
    <pre>{JSON.stringify(evidence, null, 2)}</pre>
  {/if}
</details>

<style>
  .preflight { margin-top: 21px; }
  h3 { margin: 0 0 8px; }
  h4 { margin: 12px 0 4px; }
  .budget { padding: 12px 15px; }
  .budget p { margin: 6px 0; }
  .budget .status { display: flex; gap: 7px; align-items: start; color: var(--c-text); font-weight: 600; }
  .status :global(svg) { flex: none; margin-top: 2px; }
  dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr)); gap: 10px 14px; padding: 10px 0; border-top: 1px solid var(--c-border); border-bottom: 1px solid var(--c-border); }
  dd { margin: 3px 0 0; font-weight: 600; font-variant-numeric: tabular-nums; }
  dt, small, .hardware { color: var(--c-text-3); font-size: 12px; }
  ol, .notes { padding-inline-start: 20px; margin: 5px 0; }
  .paths { overflow-wrap: anywhere; }
  .disk { list-style: none; padding: 0; margin: 0; }
  .disk li { display: grid; gap: 3px; padding: 6px 0; }
  .disk li + li { border-top: 1px solid var(--c-border); }
  .notice { margin: 8px 0; }
  .problem { color: var(--c-danger); background: var(--c-danger-soft); border-color: var(--c-danger); }
  .notice a { display: inline-block; margin-top: 4px; }
  pre { font-size: 12px; overflow: auto; }
</style>
