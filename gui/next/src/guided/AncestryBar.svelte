<script lang="ts">
  import { ancestryColour } from "./ancestry.ts";

  let { rows }: { rows: { label: string; share: number }[] } = $props();
</script>

<div class="ancestry-chart" aria-hidden="true">
  {#each rows as row, index (row.label)}
    {#if row.share > 0}<span style:flex-grow={row.share} style:background={ancestryColour(index)}></span>{/if}
  {/each}
</div>

<style>
  .ancestry-chart {
    display: flex;
    gap: 2px;
    overflow: hidden;
    border-radius: 4px;
  }
  span {
    flex-basis: 0;
    height: 18px;
  }
</style>
