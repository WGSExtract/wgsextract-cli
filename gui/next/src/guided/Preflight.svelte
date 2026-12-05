<script lang="ts">
  import { estimatedBytes, type Preflight } from "./preflight.svelte.ts";
  import { repairTarget } from "../tools/context.ts";
  import { desktopToken } from "../settings/api.ts";
  import { dependencyTarget } from "../settings/dependency-route.ts";
  import EstimateSummary from "./EstimateSummary.svelte";
  import { message } from "../locale.ts";

  let {
    check,
    op,
    compact = false,
    part = "all",
  }: { check: Preflight; op?: string; compact?: boolean; part?: "all" | "summary" | "notices" } = $props();
  const outcome = $derived(check.current);
  const checked = $derived(outcome?.state === "checked" ? outcome.estimate : undefined);
</script>

{#snippet recheck()}
  <button class="ui-button" data-size="small" type="button" onclick={() => check.recheck()}>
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
      <small role="alert">{outcome.message}</small>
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
          {@const repair = op ? repairTarget(item, op) : undefined}
          {@const dependency = desktopToken() && dependencyTarget(item, location.hash.slice(1))}
          <li>
            {item.message}
            {#if repair}<a href={repair.href} onclick={repair.remember}>{repair.label}</a>{/if}
            {#if dependency}<a href={dependency.href}>{dependency.label}</a>{/if}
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
    padding-inline-start: 20px;
    margin: 0;
    font-size: 13px;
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
