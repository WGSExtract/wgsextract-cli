<script lang="ts">
  import StateSpinner from "./StateSpinner.svelte";

  let { label, example = false }: { label: string; example?: boolean } = $props();
</script>

<div class="sheet sheet-pad loading-state" role={example ? undefined : "status"}>
  <div class="loading-label"><StateSpinner />{label}</div>
  <span class="skeleton" aria-hidden="true"></span>
  <span class="skeleton" aria-hidden="true"></span>
  <span class="skeleton" aria-hidden="true"></span>
</div>

<style>
  .loading-state {
    display: grid;
    gap: 10px;
  }
  .loading-label {
    display: flex;
    align-items: center;
    gap: 8px;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .skeleton {
    height: 10px;
    width: 52%;
    border-radius: 4px;
    background: var(--c-surface-3);
  }
  .skeleton:nth-child(2) {
    width: 60%;
    height: 12px;
  }
  .skeleton:nth-child(3) {
    width: 40%;
  }
</style>
