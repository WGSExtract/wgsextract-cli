<script lang="ts">
  import { estimatedBytes, estimatedTime, type Preflight } from "./preflight.svelte.ts";

  let { check, destination }: { check: Preflight; destination?: string } = $props();
  const outcome = $derived(check.current);
</script>

<div class="preflight">
  {#if outcome?.state === "checking"}
    <small role="status">Checking local inputs and disk space…</small>
  {:else if outcome?.state === "unavailable"}
    <small role="status">Offline estimate unavailable.</small>
    <button class="guided-button" type="button" onclick={check.recheck}>Recheck estimate</button>
  {:else if outcome?.state === "rejected"}
    <small role="alert">{outcome.message}</small>
    <button class="guided-button" type="button" onclick={check.recheck}>Recheck estimate</button>
  {:else if outcome?.state === "checked"}
    {@const estimate = outcome.estimate}
    <small role="status">
      Output: <strong>{estimatedBytes(estimate.output_bytes)}</strong> ·
      Temporary space: <strong>{estimatedBytes(estimate.temp_bytes)}</strong> ·
      Time: <strong>{estimatedTime(estimate.wall_time_class)}</strong>
    </small>
    {#if destination}<small>Save under <code>{destination}</code></small>{/if}
    {#each estimate.disk ?? [] as disk (disk)}
      <small title={disk.paths.join("\n")}>Disk: {estimatedBytes(disk.available_bytes)} available · {estimatedBytes(disk.estimated_bytes)} needed</small>
    {/each}
    {#if estimate.diagnostics.length}
      <ul>
        {#each estimate.diagnostics as item (item)}
          <li>{item.message}</li>
        {/each}
      </ul>
    {/if}
    <button class="guided-button" type="button" onclick={check.recheck}>Recheck estimate</button>
  {/if}
</div>

<style>
  .preflight { display: grid; justify-items: start; gap: 4px; min-width: 0; overflow-wrap: anywhere; }
  ul { padding-inline-start: 20px; margin: 0; font-size: 13px; }
</style>
