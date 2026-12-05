<script lang="ts">
  import { estimatedBytes, type Preflight } from "./preflight.svelte.ts";
  import { repairTarget } from "../tools/context.ts";
  import { desktopToken } from "../settings/api.ts";
  import { dependencyTarget } from "../settings/dependency-route.ts";
  import EstimateSummary from "./EstimateSummary.svelte";

  let { check, op, compact = false }: { check: Preflight; op?: string; compact?: boolean } = $props();
  const outcome = $derived(check.current);
</script>

{#snippet recheck()}
  <button class="ui-button" data-size="small" type="button" onclick={() => check.recheck()}>Recheck estimate</button>
{/snippet}

<div class="preflight" class:compact>
  {#if outcome?.state === "checking"}
    <small role="status">Checking local inputs and disk space…</small>
  {:else if outcome?.state === "unavailable"}
    <small role="status">Offline estimate unavailable.</small>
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
          Disk: {estimatedBytes(disk.available_bytes)} available · {estimatedBytes(disk.estimated_bytes)} needed
        </small>
      {/each}
      {#if compact && !estimate.disk?.length}<small>Disk space available: Unknown</small>{/if}
      {@render recheck()}
    </div>
    {#if estimate.diagnostics.length}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll longer diagnostics.) -->
      <ul
        class:bounded={compact && estimate.diagnostics.length > 3}
        tabindex={compact && estimate.diagnostics.length > 3 ? 0 : undefined}
        aria-label="Check results"
      >
        {#each estimate.diagnostics as item (item)}
          {@const repair = op ? repairTarget(item, op) : undefined}
          {@const dependency = desktopToken() && dependencyTarget(item, location.hash.slice(1))}
          <li>
            {item.message}
            {#if repair}<a href={repair.href} onclick={repair.remember}>{repair.label}</a>{/if}
            {#if dependency}<a href={dependency.href}>{dependency.label}</a>{/if}
          </li>
        {/each}
      </ul>
    {:else if !estimate.ready}
      <small role="status">Check the local inputs before starting.</small>
    {/if}
  {/if}
</div>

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
  .compact ul {
    padding-inline-start: 16px;
  }
  .bounded {
    max-block-size: min(20vh, 7rem);
    overflow: auto;
    overscroll-behavior: contain;
  }
</style>
