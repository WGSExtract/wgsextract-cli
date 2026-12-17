<script lang="ts">
  import { bytes } from "../../jobs/format.ts";
  import { formatNumber, message, plural } from "../../locale.ts";
  import { summarizeStorageBreakdown, type StorageCategoryId, type StorageFileInput } from "./storage-breakdown.ts";

  let {
    files,
    class: className = "",
  }: {
    files: readonly StorageFileInput[];
    class?: string;
  } = $props();

  const breakdown = $derived(summarizeStorageBreakdown(files));

  const categoryColors: Readonly<Record<StorageCategoryId, string>> = {
    alignment: "var(--v2-s1)",
    fastq: "var(--v2-s2)",
    variant: "var(--v2-s3)",
    microarray: "var(--v2-s7)",
    dfasta: "var(--c-text-2)",
    hfasta: "var(--v2-s6)",
    other: "var(--c-text-3)",
  };

  const categoryKeys: Readonly<Record<StorageCategoryId, string>> = {
    alignment: "next.library.storage.alignment",
    fastq: "next.library.storage.fastq",
    variant: "next.library.storage.variant",
    microarray: "next.library.storage.microarray",
    dfasta: "next.library.storage.dfasta",
    hfasta: "next.library.storage.hfasta",
    other: "next.library.storage.other",
  };

  function categoryLabel(id: StorageCategoryId): string {
    return message(categoryKeys[id]);
  }
</script>

{#if breakdown.categories.length > 0 && breakdown.totalBytes > 0}
  <section
    class={["storage-breakdown", className].filter(Boolean).join(" ")}
    aria-label={message("next.library.storage.label")}
  >
    <div class="storage-bar" aria-hidden="true">
      {#each breakdown.categories as category (category.id)}
        <span
          class="storage-segment"
          style:flex-grow={category.bytes}
          style:background-color={categoryColors[category.id]}
          title={`${categoryLabel(category.id)} · ${bytes(category.bytes)}`}
        ></span>
      {/each}
    </div>
    <ul class="storage-legend">
      {#each breakdown.categories as category (category.id)}
        <li class="storage-item">
          <span class="storage-swatch" aria-hidden="true" style:background-color={categoryColors[category.id]}></span>
          <span class="storage-name">{categoryLabel(category.id)}</span>
          <span class="storage-meta">{`${formatNumber(category.count)} · ${bytes(category.bytes)}`}</span>
        </li>
      {/each}
      <li class="storage-total">{message("next.library.storage.total", { size: bytes(breakdown.totalBytes) })}</li>
      {#if breakdown.onlineOnlyCount > 0}
        <li class="storage-online">
          {plural(
            {
              one: "next.library.storage.onlineOnly.one",
              other: "next.library.storage.onlineOnly.other",
            },
            breakdown.onlineOnlyCount
          )}
        </li>
      {/if}
    </ul>
  </section>
{/if}

<style>
  .storage-breakdown {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-2) var(--sp-3);
    margin-block-end: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    min-inline-size: 0;
    max-inline-size: 100%;
    box-sizing: border-box;
  }
  .storage-bar {
    display: flex;
    gap: 2px;
    block-size: 6px;
    border-radius: var(--r-pill);
    overflow: hidden;
    background: var(--c-surface-2);
  }
  .storage-segment {
    flex-basis: 0;
    min-inline-size: 4px;
    block-size: 100%;
  }
  .storage-legend {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--sp-1) var(--sp-3);
    list-style: none;
    margin: 0;
    padding: 0;
    font-size: var(--fs-xs);
    color: var(--c-text-2);
    font-variant-numeric: tabular-nums;
  }
  .storage-item {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px;
    min-inline-size: 0;
    max-inline-size: 100%;
    overflow-wrap: anywhere;
  }
  .storage-swatch {
    flex: none;
    inline-size: 8px;
    block-size: 8px;
    border-radius: var(--r-pill);
  }
  .storage-name {
    color: var(--c-text);
    font-weight: var(--fw-semibold);
  }
  .storage-meta {
    color: var(--c-text-2);
  }
  .storage-total {
    margin-inline-start: auto;
    color: var(--c-text);
    font-weight: var(--fw-semibold);
  }
  .storage-online {
    color: var(--c-text-3);
  }
  @container main (max-width: 520px) {
    .storage-total {
      margin-inline-start: 0;
    }
  }
</style>
