<script lang="ts">
  import { estimatedBytes, type Preflight } from "./preflight.svelte.ts";
  import { repairTarget } from "../tools/context.ts";
  import EstimateSummary from "./EstimateSummary.svelte";

  let { check, op, compact = false }: { check: Preflight; op?: string; compact?: boolean } = $props();
  const outcome = $derived(check.current);
</script>

<div class="preflight">
  {#if outcome?.state === "checking"}
    <small role="status">Checking local inputs and disk space…</small>
  {:else if outcome?.state === "unavailable"}
    <small role="status">Offline estimate unavailable.</small>
    <button class="ui-button" data-size="small" type="button" onclick={check.recheck}>Recheck estimate</button>
  {:else if outcome?.state === "rejected"}
    <small role="alert">{outcome.message}</small>
    <button class="ui-button" data-size="small" type="button" onclick={check.recheck}>Recheck estimate</button>
  {:else if outcome?.state === "checked"}
    {@const estimate = outcome.estimate}
    {#if !compact}<EstimateSummary {check} />{/if}
    {#each estimate.disk ?? [] as disk (disk)}
      <small title={disk.paths.join("\n")}>Disk: {estimatedBytes(disk.available_bytes)} available · {estimatedBytes(disk.estimated_bytes)} needed</small>
    {/each}
    {#if estimate.diagnostics.length}
      <ul>
        {#each estimate.diagnostics as item (item)}
          {@const repair = op ? repairTarget(item, op) : undefined}
          <li>{item.message} {#if repair}<a href={repair.href} onclick={repair.remember}>{repair.label}</a>{/if}</li>
        {/each}
      </ul>
    {/if}
    <button class="ui-button" data-size="small" type="button" onclick={check.recheck}>Recheck estimate</button>
  {/if}
</div>

<style>
  .preflight { display: grid; justify-items: start; gap: 4px; min-width: 0; overflow-wrap: anywhere; }
  ul { padding-inline-start: 20px; margin: 0; font-size: 13px; }
</style>
