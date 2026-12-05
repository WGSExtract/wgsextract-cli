<script lang="ts">
  import Segmented from "../components/Segmented.svelte";
  import { message } from "../locale.ts";

  let {
    label,
    options,
    value,
    disabled = false,
    segmented = true,
    change,
  }: {
    label: string;
    options: readonly { value: string; label: string; disabled?: boolean }[];
    value: string;
    disabled?: boolean;
    segmented?: boolean;
    change: (choice: string) => void;
  } = $props();
</script>

<div class="mode">
  {#if segmented && options.length <= 4}
    <strong aria-hidden="true">{label}</strong>
    <Segmented {label} {options} {value} {change} {disabled} />
  {:else}
    <label>
      <strong>{label}</strong>
      <select class="tool-input" {value} {disabled} onchange={(event) => change(event.currentTarget.value)}>
        {#each options as item (item.value)}
          <option value={item.value} disabled={item.disabled}>
            {item.disabled ? message("next.recipe.unavailableMode", { mode: item.label }) : item.label}
          </option>
        {/each}
      </select>
    </label>
  {/if}
</div>

<style>
  .mode,
  label {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px 10px;
  }
  strong {
    font-size: 13px;
  }
  select {
    max-width: 100%;
  }
</style>
