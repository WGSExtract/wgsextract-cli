<script lang="ts">
  import { estimateParts, type GuidedEstimate } from "./estimate-format.ts";

  let { estimate }: { estimate?: GuidedEstimate } = $props();
  const parts = $derived(estimateParts(estimate));
  const separator = " · ";
</script>

{#if parts.length}
  <small class="estimate-summary" role="status">
    {#each parts as part, index (part.key)}{#if index > 0}{separator}{/if}<span title={part.title}>
        {#if part.label}{part.label} <strong>{part.value}</strong>{:else}{part.value}{/if}
      </span>{/each}
  </small>
{/if}
