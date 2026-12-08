<script lang="ts">
  import { estimatedBytes, type Preflight } from "./preflight.svelte.ts";
  import type { JobsApi } from "../jobs/api.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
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
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
  } = $props();
  const outcome = $derived(check.current);
  const checked = $derived(outcome?.state === "checked" ? outcome.estimate : undefined);
  // A recheck would replace a prompt whose download is not yet confirmed.
  let pendingDownloads = $state(0);
</script>

{#snippet recheck()}
  <button
    class="ui-button"
    data-size="small"
    type="button"
    disabled={pendingDownloads > 0}
    onclick={() => check.recheck()}
  >
    {message("next.ui.guided.preflight.recheck-estimate")}
  </button>
{/snippet}

{#if part !== "notices"}<div class="preflight" class:compact>
    {#if outcome?.state === "checking"}
      <small role="status">{message("next.ui.guided.preflight.checking-local-inputs-and-disk-space")}</small>
    {:else if outcome?.state === "unavailable"}
      <small role="status">{message("next.ui.guided.preflight.offline-estimate-unavailable")}</small>
      {@render recheck()}
    {:else if outcome?.state === "rejected"}
      <FailureNotice diagnostic={outcome.error} {op} announce="alert" inline />
      {@render recheck()}
    {:else if outcome?.state === "checked"}
      {@const estimate = outcome.estimate}
      {#if !compact}<EstimateSummary {check} />{/if}
      <div class="space-check">
        {#each estimate.disk ?? [] as disk (disk)}
          <small title={disk.paths.join("\n")}>
            {message("next.ui.guided.preflight.capacity", {
              available: estimatedBytes(disk.available_bytes),
              needed: estimatedBytes(disk.estimated_bytes),
            })}
          </small>
        {/each}
        {#if compact && !estimate.disk?.length}<small>
            {message("next.ui.guided.preflight.disk-space-available-unknown")}
          </small>{/if}
        {@render recheck()}
      </div>
    {/if}
  </div>{/if}
{#if part !== "summary" && checked && (checked.diagnostics.length || !checked.ready)}
  <div class="preflight-notices" class:separate={part === "notices"}>
    {#if checked.diagnostics.length}
      <ul aria-label={message("next.context.checkResults")}>
        {#each checked.diagnostics as item (item)}
          {@const target = downloadTarget(item)}
          <li>
            <FailureNotice
              diagnostic={item}
              {op}
              inline
              kind={item.severity === "warning" ? "info" : "failed"}
              actions={target ? downloadAction : undefined}
            />
            {#snippet downloadAction()}
              {#if target}
                <PublicDataPrompt
                  {target}
                  {params}
                  {origin}
                  {api}
                  {disabled}
                  primary={item.severity !== "warning"}
                  {onStarted}
                  onPendingChange={(active: boolean) => {
                    pendingDownloads = Math.max(0, pendingDownloads + (active ? 1 : -1));
                  }}
                  onDownloaded={() => {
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
  .space-check {
    display: grid;
    justify-items: start;
    gap: 4px;
  }
  .compact .space-check {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 10px;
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
