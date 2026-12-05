<script lang="ts">
  import RegionChoice from "./RegionChoice.svelte";
  import type { ComponentProps } from "svelte";

  let {
    label,
    help,
    ...choice
  }: Omit<ComponentProps<typeof RegionChoice>, "id" | "description"> & {
    label: string;
    help?: string;
  } = $props();
</script>

<div class="region-row">
  <div>
    <strong id="tool-field-region-label">{label}</strong>
    {#if help}<small id="tool-field-region-help">{help}</small>{/if}
  </div>
  <RegionChoice id="tool-field-region" description={help ? "tool-field-region-help" : undefined} {...choice} />
</div>

<style>
  .region-row {
    display: grid;
    grid-template-columns: minmax(0, 0.62fr) minmax(0, 1fr);
    align-items: center;
    gap: 8px 18px;
    padding: 12px 0;
  }
  small {
    display: block;
    color: var(--c-text-3);
  }
  @media (max-width: 650px) {
    .region-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
