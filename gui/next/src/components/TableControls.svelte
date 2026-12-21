<script lang="ts" generics="K extends string">
  import { ArrowDown, ArrowUp, RotateCcw } from "@lucide/svelte";
  import type { Snippet } from "svelte";
  import { message } from "../locale.ts";
  import type { SortOption, TableSort } from "./table-sort.ts";

  let {
    query = $bindable(""),
    searchLabel,
    disabled = false,
    compact = false,
    sort = null,
    sortColumns = [],
    onSortChange,
    total,
    shown,
    filtering,
    noMatchesMessage,
    onClearFilters,
    toolbarClass = "",
    leading,
    filters,
    trailing,
  }: {
    query?: string;
    searchLabel: string;
    disabled?: boolean;
    compact?: boolean;
    sort?: TableSort<K> | null;
    sortColumns?: readonly SortOption<K>[];
    onSortChange?: (next: TableSort<K> | null) => void;
    total: number;
    shown: number;
    filtering: boolean;
    noMatchesMessage: string;
    onClearFilters: () => void;
    toolbarClass?: string;
    leading?: Snippet;
    filters?: Snippet;
    trailing?: Snippet;
  } = $props();

  const sortSelectId = $props.id();
  const hasSort = $derived(sortColumns.length > 0 && Boolean(onSortChange));
  const emptyFiltered = $derived(total > 0 && shown === 0 && filtering);
  const directionLabel = $derived(
    sort?.direction === "descending" ? message("next.table.sortDescending") : message("next.table.sortAscending")
  );
  const matchAnnouncement = $derived(
    total > 0 && shown > 0 ? message("next.table.showingCount", { shown, total }) : ""
  );

  function chooseSortColumn(event: Event & { currentTarget: HTMLSelectElement }) {
    if (!onSortChange) return;
    const selected = sortColumns.find((option) => option.id === event.currentTarget.value);
    if (!selected) {
      onSortChange(null);
      return;
    }
    onSortChange({
      column: selected.id,
      direction: sort?.column === selected.id ? sort.direction : "ascending",
    });
  }

  function toggleSortDirection() {
    if (!onSortChange || !sort) return;
    onSortChange({
      column: sort.column,
      direction: sort.direction === "ascending" ? "descending" : "ascending",
    });
  }
</script>

<div class={`inventory-toolbar ${toolbarClass}`.trim()}>
  {#if leading}
    <div class="table-toolbar-leading">
      {@render leading()}
    </div>
  {/if}
  <div class="inventory-controls">
    {#if filters}
      {@render filters()}
    {/if}
    <input
      type="search"
      class="inventory-search"
      bind:value={query}
      {disabled}
      placeholder={searchLabel}
      aria-label={searchLabel}
    />
    {#if hasSort}
      <div class="inventory-filter table-mobile-sort">
        <label for={sortSelectId}>{message("next.table.sortBy")}</label>
        <select id={sortSelectId} value={sort?.column ?? ""} {disabled} onchange={chooseSortColumn}>
          <option value="">{message("next.table.defaultOrder")}</option>
          {#each sortColumns as option (option.id)}
            <option value={option.id}>{option.label}</option>
          {/each}
        </select>
        {#if sort}
          <button
            type="button"
            class="ui-button table-direction-toggle"
            data-size="small"
            {disabled}
            aria-label={message("next.table.sortDirection", { direction: directionLabel })}
            title={directionLabel}
            onclick={toggleSortDirection}
          >
            {#if sort.direction === "descending"}
              <ArrowDown size={16} aria-hidden="true" />
            {:else}
              <ArrowUp size={16} aria-hidden="true" />
            {/if}
          </button>
        {/if}
      </div>
      {#if !compact || sort}
        <button
          type="button"
          class="ui-button table-reset-order"
          class:compact
          data-size="small"
          disabled={disabled || !sort}
          onclick={() => onSortChange?.(null)}
        >
          <RotateCcw size={16} aria-hidden="true" />
          <span>{message("next.table.resetOrder")}</span>
        </button>
      {/if}
    {/if}
    <span
      class="table-match-count"
      class:visually-hidden={!filtering || !matchAnnouncement}
      role="status"
      aria-live="polite"
      aria-atomic="true"
    >
      {matchAnnouncement}
    </span>
  </div>
  {#if trailing}
    <div class="table-toolbar-trailing">
      {@render trailing()}
    </div>
  {/if}
</div>

{#if emptyFiltered}
  <div class="table-filter-empty" role="status">
    <p>{noMatchesMessage}</p>
    <button type="button" class="ui-button" data-size="small" onclick={onClearFilters}>
      {message("next.table.clearFilters")}
    </button>
  </div>
{/if}

<style>
  .table-toolbar-leading :global(:is(h2, p)) {
    margin: 0;
  }
  .table-toolbar-trailing {
    display: flex;
    align-items: center;
    gap: var(--sp-2);
  }
  .table-mobile-sort {
    display: none;
    max-inline-size: 100%;
  }
  .table-mobile-sort select {
    min-inline-size: 0;
    max-inline-size: 100%;
  }
  .table-direction-toggle {
    padding-inline: 8px;
  }
  .table-match-count {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .table-filter-empty {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-2) var(--sp-4);
    padding-block: var(--sp-3);
  }
  .table-filter-empty p {
    margin: 0;
  }
  @media (max-width: 720px) {
    .table-reset-order.compact {
      display: none;
    }
    .table-mobile-sort {
      display: inline-flex;
      flex-wrap: wrap;
    }
    .table-toolbar-trailing {
      flex: 1 1 auto;
    }
  }
</style>
