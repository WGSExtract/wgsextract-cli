<script lang="ts">
  import { Mars, Venus } from "@lucide/svelte";
  import { sexIconName } from "./sex-icon.ts";

  let { value, label = value }: { value?: string; label?: string } = $props();
  const icon = $derived(sexIconName(value));
</script>

<span class="sex-value">
  {#if icon === "mars"}<Mars size={14} aria-hidden="true" />{:else if icon === "venus"}<Venus
      size={14}
      aria-hidden="true"
    />{/if}
  {label}
</span>

<style>
  .sex-value {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    vertical-align: baseline;
  }
  .sex-value :global(svg) {
    flex: none;
  }
</style>
