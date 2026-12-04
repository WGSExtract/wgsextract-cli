<script lang="ts">
  let { rows }: { rows: { label: string; share: number }[] } = $props();
</script>

<div class="ancestry-chart" aria-hidden="true">
  {#each rows as row (row.label)}
    {#if row.share > 0}<span style:flex-grow={row.share}></span>{/if}
  {/each}
</div>

<style>
  .ancestry-chart { display: flex; gap: 2px; margin-block-end: 8px; overflow: hidden; border-radius: var(--r-sm); }
  span { flex-basis: 0; height: 10px; background: var(--c-primary); }
  span:nth-child(4n + 2) { background: var(--c-info); }
  span:nth-child(4n + 3) { background: var(--c-accent); }
  span:nth-child(4n) { background: var(--c-warn); }
</style>
