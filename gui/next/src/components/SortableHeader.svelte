<script lang="ts" generics="K extends string">
  import { ArrowDown, ArrowUp, ArrowUpDown } from "@lucide/svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { message } from "../locale.ts";
  import { ariaSort, type TableSort } from "./table-sort.ts";

  let {
    column,
    label,
    sort,
    onSort,
    align = "start",
    disabled = false,
  }: {
    column: K;
    label: string;
    sort: TableSort<K> | null;
    onSort: (column: K) => void;
    align?: "start" | "end";
    disabled?: boolean;
  } = $props();

  const compact = new MediaQuery("(max-width: 720px)");
  const direction = $derived(ariaSort(sort, column));
  const active = $derived(direction !== "none");
</script>

<th scope="col" class:num={align === "end"} aria-sort={direction}>
  <button
    type="button"
    class="table-sort-button"
    class:active
    class:num={align === "end"}
    tabindex={compact.current ? -1 : undefined}
    title={message("next.table.sortColumnTooltip", { column: label })}
    {disabled}
    onclick={() => onSort(column)}
  >
    <span>{label}</span>
    {#if direction === "ascending"}
      <ArrowUp size={16} class="table-sort-icon" aria-hidden="true" />
    {:else if direction === "descending"}
      <ArrowDown size={16} class="table-sort-icon" aria-hidden="true" />
    {:else}
      <ArrowUpDown size={16} class="table-sort-icon table-sort-icon-idle" aria-hidden="true" />
    {/if}
  </button>
</th>

<style>
  .table-sort-button {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 4px;
    margin: -2px -4px;
    border: 0;
    border-radius: var(--r-sm);
    background: transparent;
    color: inherit;
    font: inherit;
    font-weight: inherit;
    letter-spacing: inherit;
    text-align: inherit;
    cursor: pointer;
    max-inline-size: 100%;
  }
  .table-sort-button.num {
    justify-content: flex-end;
    margin-inline-start: auto;
  }
  .table-sort-button:hover:not(:disabled) {
    color: var(--c-text);
    background: var(--c-surface-2);
  }
  .table-sort-button.active {
    color: var(--c-text);
    font-weight: 600;
  }
  .table-sort-button:focus-visible {
    outline: 2px solid var(--c-focus);
    outline-offset: 2px;
  }
  .table-sort-button:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
  .table-sort-button :global(.table-sort-icon) {
    flex: none;
  }
  .table-sort-button :global(.table-sort-icon-idle) {
    opacity: 0.45;
  }
  .table-sort-button:hover:not(:disabled) :global(.table-sort-icon-idle) {
    opacity: 0.85;
  }
</style>
