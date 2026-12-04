<script lang="ts">
  import { yHaplogroupDisplay } from "../y-result.ts";

  let { value, note }: { value: string; note?: string } = $props();
  const call = $derived(yHaplogroupDisplay(value));
</script>

<strong><bdi>{call.label}</bdi></strong>
{#if note}<small>{note}</small>{/if}
{#if call.basal}<small>Low confidence: basal call</small>{/if}
{#if call.exclusions}
  <details>
    <summary>Excluded subclades</summary>
    <p><bdi>{call.exclusions.join(", ")}</bdi></p>
  </details>
{/if}

<style>
  small { display: block; }
  details { margin-block-start: 4px; font-size: var(--fs-sm, 13px); }
  summary { cursor: pointer; }
  p { margin-block: 4px 0; overflow-wrap: anywhere; }
</style>
