<script lang="ts">
  import type { Snippet } from "svelte";

  let { title, description, actions }: { title: string; description?: string; actions?: Snippet } = $props();
</script>

<div class="sheet empty-state">
  <h2>{title}</h2>
  {#if description}<p>{description}</p>{/if}
  {#if actions}<div class="state-actions">{@render actions()}</div>{/if}
</div>

<style>
  .empty-state {
    display: grid;
    justify-items: center;
    gap: 8px;
    padding: 38px 20px;
    text-align: center;
  }
  h2,
  p {
    margin: 0;
  }
  h2 {
    font-size: 17px;
  }
  p {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    max-width: 72ch;
  }
  .state-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 8px;
    margin-top: 3px;
  }
</style>
