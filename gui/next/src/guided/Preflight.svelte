<script lang="ts">
  import { estimateParts } from "./estimate-format.ts";
  import type { Preflight } from "./preflight.svelte.ts";
  import type { JobsApi } from "../jobs/api.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import InlineRepairAction from "../tools/InlineRepairAction.svelte";
  import { canInlineRepair } from "../tools/inline-repair.ts";
  import PublicDataPrompt from "../tools/PublicDataPrompt.svelte";
  import { downloadTarget } from "../tools/public-data.ts";
  import type { Params } from "../tools/schema.ts";
  import EstimateSummary from "./EstimateSummary.svelte";

  let {
    check,
    op,
    compact = false,
    part = "all",
    params,
    origin,
    api,
    disabled = false,
    allowDownloads = true,
    onApproving,
    onStarted,
    onDownloaded,
  }: {
    check: Preflight;
    op?: string;
    compact?: boolean;
    part?: "all" | "summary" | "notices";
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    allowDownloads?: boolean;
    onApproving?: () => void;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
  } = $props();
  const outcome = $derived(check.current);
  const checked = $derived(outcome?.state === "checked" ? outcome.estimate : undefined);
  const hasSummary = $derived(
    outcome?.state === "checking" ||
      outcome?.state === "unavailable" ||
      outcome?.state === "rejected" ||
      (checked !== undefined && estimateParts(checked).length > 0)
  );
</script>

{#snippet checkAgain()}
  <button class="ui-button" data-size="small" type="button" onclick={() => check.recheck()}>
    {message("next.ui.guided.preflight.check-again")}
  </button>
{/snippet}

{#if part !== "notices" && hasSummary}
  <div class="preflight" class:compact>
    {#if outcome?.state === "checking"}
      <small role="status">{message("next.ui.guided.preflight.checking-local-inputs-and-disk-space")}</small>
    {:else if outcome?.state === "unavailable"}
      <small role="status">{message("next.ui.guided.preflight.offline-estimate-unavailable")}</small>
      {@render checkAgain()}
    {:else if outcome?.state === "rejected"}
      <FailureNotice diagnostic={outcome.error} {op} announce="alert" inline />
      {@render checkAgain()}
    {:else if checked}
      <EstimateSummary estimate={checked} />
    {/if}
  </div>
{/if}
{#if part !== "summary" && checked && (checked.diagnostics.length || !checked.ready)}
  <div class="preflight-notices" class:separate={part === "notices"}>
    {#if checked.diagnostics.length}
      <ul aria-label={message("next.context.checkResults")}>
        {#each checked.diagnostics as item (item)}
          {@const target = allowDownloads ? downloadTarget(item) : undefined}
          {@const inlineRepair = canInlineRepair(item.repair, op) ? item.repair : undefined}
          <li>
            <FailureNotice
              diagnostic={item}
              {op}
              inline
              kind={item.severity === "warning" ? "info" : "failed"}
              actions={target || inlineRepair ? diagnosticActions : undefined}
              onFolderAllowed={() => check.recheck()}
            />
            {#snippet diagnosticActions()}
              {#if target}
                <PublicDataPrompt
                  {target}
                  {params}
                  {origin}
                  {api}
                  {disabled}
                  diagnostics={checked.diagnostics}
                  primary={item.severity !== "warning"}
                  {onApproving}
                  {onStarted}
                  onInteractionChange={check.downloadInteractionChanged}
                  onDownloaded={() => {
                    check.recheck();
                    onDownloaded?.();
                  }}
                />
              {/if}
              {#if inlineRepair}
                <InlineRepairAction
                  repair={inlineRepair}
                  code={item.code}
                  {api}
                  {origin}
                  {disabled}
                  primary={item.severity !== "warning" && !target}
                  onInteractionChange={check.downloadInteractionChanged}
                  onRepaired={() => {
                    check.recheck();
                    onDownloaded?.();
                  }}
                />
              {/if}
            {/snippet}
          </li>
        {/each}
      </ul>
    {:else}
      <small role="status">{message("next.context.checkLocalInputs")}</small>
    {/if}
  </div>
{/if}

<style>
  .preflight {
    display: grid;
    justify-items: start;
    gap: 4px;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .preflight.compact {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 4px 8px;
  }
  ul {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  li + li {
    margin-block-start: 8px;
  }
  .preflight-notices {
    margin-block: 4px;
  }
  .separate {
    margin-block: 12px;
    padding: 8px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    background: var(--c-surface);
  }
</style>
