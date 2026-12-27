<script lang="ts">
  import { message } from "../locale.ts";
  import { ChevronRight } from "@lucide/svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { stageLabel } from "../jobs/details.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import type { Capabilities, Description, Diagnostic, Estimate } from "./api.ts";
  import { bytes, duration, positiveBytes } from "./estimates.ts";
  import InlineRepairAction from "./InlineRepairAction.svelte";
  import { canInlineRepair } from "./inline-repair.ts";
  import PublicDataPrompt from "./PublicDataPrompt.svelte";
  import { downloadTarget } from "./public-data.ts";
  import type { Params } from "./schema.ts";

  let {
    plan,
    hardware,
    operation,
    blocking,
    params,
    origin,
    api,
    disabled = false,
    onStarted,
    onDownloaded,
    onPendingChange,
  }: {
    plan?: Estimate;
    hardware?: Capabilities;
    operation: Description;
    blocking?: Diagnostic;
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
    onPendingChange?: (pending: boolean) => void;
  } = $props();
  const resources = $derived(
    plan
      ? [
          ["duration", message("next.ui.tools.preflight.duration"), duration(plan)],
          [
            "cpu-threads",
            message("next.ui.tools.preflight.cpu-threads"),
            plan.threads != null && plan.threads > 0 ? plan.threads : undefined,
          ],
          ["peak-memory", message("next.ui.tools.preflight.peak-memory"), positiveBytes(plan.memory_bytes)],
          ["output-space", message("next.ui.tools.preflight.output-space"), positiveBytes(plan.output_bytes)],
          ["temporary-space", message("next.ui.tools.preflight.temporary-space"), positiveBytes(plan.temp_bytes)],
          ["download-size", message("next.ui.tools.preflight.download-size"), positiveBytes(plan.download_bytes)],
        ].filter((entry): entry is [string, string, string | number] => entry[2] != null)
      : []
  );
  const disks = $derived(
    plan?.disk
      ?.map((row) => ({
        paths: row.paths,
        needed: positiveBytes(row.estimated_bytes),
        available: bytes(row.available_bytes),
        components: Object.entries(row.components)
          .map(([key, value]) => [key, positiveBytes(value)] as const)
          .filter((entry): entry is [string, string] => Boolean(entry[1])),
      }))
      .filter((row) => row.needed || row.available || row.components.length) ?? []
  );
  const notes = $derived(plan?.uncertainty.filter((note) => !note.startsWith("Unreported values are unknown")) ?? []);
  const machine = $derived(
    hardware
      ? [
          hardware.architecture,
          hardware.logical_cpus != null &&
            message("next.ui.tools.preflight.logical-cpus", { count: hardware.logical_cpus }),
          positiveBytes(hardware.memory_bytes) && `${positiveBytes(hardware.memory_bytes)} RAM`,
          hardware.gpu && `GPU: ${hardware.gpu}`,
        ]
          .filter(Boolean)
          .join(" · ")
      : ""
  );
  const evidence = $derived(operation.params["x-certification-evidence"]);
</script>

<section class="preflight" aria-label={message("next.ui.tools.preflight.before-you-run")}>
  <div class="sheet sheet-pad budget">
    <header>
      <h3>{message("next.ui.tools.preflight.before-you-run")}</h3>
    </header>
    {#if !plan}
      <p>{message("next.ui.tools.preflight.wgs-extract-checks-complete-inputs-offline")}</p>
    {:else if !resources.some(([id]) => id !== "cpu-threads") && !disks.length}
      <p>{message("next.ui.tools.preflight.no-time-or-space-estimate-for")}</p>
    {/if}
    <div class="evidence">
      {#if plan && (resources.length || disks.length || plan.steps.length || notes.length || machine)}
        <details class="tool-disclosure">
          <summary>
            <ChevronRight size={16} aria-hidden="true" />
            {message("next.ui.tools.preflight.preflight-details")}
          </summary>
          {#if resources.length}<dl class="resources">
              {#each resources as [id, label, value] (id)}<div>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </div>{/each}
            </dl>{/if}
          {#if disks.length}
            <h4>{message("next.ui.tools.preflight.space-by-filesystem")}</h4>
            <ul class="disk">
              {#each disks as row, index (index)}
                <li>
                  {#if row.paths.length}<span class="paths">{row.paths.join(" · ")}</span>{/if}
                  {#if row.needed || row.available}
                    <strong>
                      {[
                        row.needed && message("next.ui.tools.preflight.space-needed", { size: row.needed }),
                        row.available && message("next.ui.tools.preflight.space-available", { size: row.available }),
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </strong>
                  {/if}
                  {#if row.components.length}
                    <small>
                      {row.components.map(([key, value]) => `${key.replaceAll("_", " ")}: ${value}`).join(" · ")}
                    </small>
                  {/if}
                </li>
              {/each}
            </ul>
          {/if}
          {#if plan.steps.length}
            <h4>{message("next.ui.tools.preflight.planned-steps")}</h4>
            <ol>
              {#each plan.steps as step, index (index)}<li>{stageLabel(step)}</li>{/each}
            </ol>
          {/if}
          {#if notes.length}<ul class="notes">
              {#each notes as note, index (index)}<li>{note}</li>{/each}
            </ul>{/if}
          {#if machine}<p class="hardware">{machine}</p>{/if}
        </details>
      {/if}
      <details class="tool-disclosure">
        <summary>
          <ChevronRight size={16} aria-hidden="true" />
          {message("next.ui.tools.preflight.command-certification-evidence")}
        </summary>
        <p>
          {operation.command
            ? message("next.ui.tools.preflight.command-value1", { value1: operation.command })
            : message("next.ui.tools.preflight.operation-value1", { value1: operation.op })} · {operation.certification ??
            operation.params["x-certification"] ??
            message("next.ui.tools.preflight.no-certification-reported")}
        </p>
        {#if evidence && Object.keys(evidence).length}
          <pre>{JSON.stringify(evidence, null, 2)}</pre>
        {/if}
      </details>
    </div>
  </div>
  {#if plan}
    {#each plan.diagnostics as diagnostic, index (index)}
      {#if diagnostic !== blocking}
        {@const target = downloadTarget(diagnostic)}
        {@const inlineRepair = canInlineRepair(diagnostic.repair, operation.op) ? diagnostic.repair : undefined}
        <div class="diagnostic">
          <FailureNotice
            {diagnostic}
            op={operation.op}
            kind={diagnostic.severity === "error" ? "failed" : "info"}
            actions={target || inlineRepair ? diagnosticActions : undefined}
            onFolderAllowed={onDownloaded}
          />
          {#snippet diagnosticActions()}
            {#if target}
              <PublicDataPrompt
                {target}
                {params}
                {origin}
                {api}
                {disabled}
                diagnostics={plan.diagnostics}
                {onStarted}
                {onDownloaded}
                {onPendingChange}
              />
            {/if}
            {#if inlineRepair}
              <InlineRepairAction
                repair={inlineRepair}
                code={diagnostic.code}
                {api}
                {origin}
                {disabled}
                primary={diagnostic.severity === "error" && !target}
                {onPendingChange}
                onRepaired={onDownloaded}
              />
            {/if}
          {/snippet}
        </div>
      {/if}
    {/each}
  {/if}
</section>

<style>
  .preflight {
    margin-block-start: var(--sp-4);
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--sp-1) var(--sp-3);
  }
  h3 {
    margin: 0;
  }
  .evidence {
    margin-block-start: var(--sp-2);
  }
  .evidence details {
    margin: 0;
    padding-block: var(--sp-2);
    border-block-end: 0;
  }
  .evidence details:last-child {
    padding-block-end: 0;
  }
  h4 {
    margin: 12px 0 4px;
  }
  .budget p {
    margin: var(--sp-1) 0 0;
  }
  dl {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(112px, 1fr));
    gap: 10px 14px;
    padding: 10px 0;
    border-top: 1px solid var(--c-border);
    border-bottom: 1px solid var(--c-border);
  }
  dd {
    margin: 3px 0 0;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }
  dt,
  small,
  .hardware {
    color: var(--c-text-3);
    font-size: 12px;
  }
  ol,
  .notes {
    padding-inline-start: 20px;
    margin: 5px 0;
  }
  .paths {
    overflow-wrap: anywhere;
  }
  .disk {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .disk li {
    display: grid;
    gap: 3px;
    padding: 6px 0;
  }
  .disk li + li {
    border-top: 1px solid var(--c-border);
  }
  .diagnostic {
    margin: 8px 0;
  }
  pre {
    margin: 8px 0 10px;
    padding: 10px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    background: var(--c-surface-2);
    color: var(--c-text);
    font-size: 12px;
    overflow: auto;
  }
</style>
