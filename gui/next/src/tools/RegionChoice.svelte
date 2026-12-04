<script lang="ts">
  import type { Draft } from "./schema.ts";
  import type { RegionMode } from "./recipes.ts";

  let { id, description, region, gene, mode, allowWhole, error, disabled, update, choose }: {
    id: string; description?: string; region?: Draft; gene?: Draft; mode: RegionMode; allowWhole: boolean;
    error?: string; disabled: boolean; choose: (mode: RegionMode) => void;
    update: (name: "region" | "gene", value: string) => void;
  } = $props();
  const inputId = $derived(mode === "gene" ? "tool-field-gene" : id);
  const help = $derived([description, error ? `${id}-error` : undefined].filter(Boolean).join(" ") || undefined);
  const options = $derived([
    ...(allowWhole ? [{ key: "whole" as const, label: "Whole genome" }] : []),
    { key: "chromosomes" as const, label: "Chromosomes" },
    ...(gene !== undefined ? [{ key: "gene" as const, label: "A gene" }] : []),
    { key: "coordinates" as const, label: "Type it" },
  ]);
</script>

<div class="scope">
  <div class="recipe-segments" role="group" aria-labelledby={`${id}-label`} aria-describedby={description}>
    {#each options as option (option.key)}
      <button type="button" aria-pressed={mode === option.key}
        {disabled} onclick={() => choose(option.key)}>{option.label}</button>
    {/each}
  </div>
  {#if mode !== "whole"}
    <label class="visually-hidden" for={inputId}>{mode === "gene" ? "Gene symbol" : mode === "chromosomes" ? "Chromosome names" : "Region coordinates"}</label>
    <input id={inputId} class="tool-input" {disabled} aria-describedby={help} aria-invalid={Boolean(error)} aria-required="true"
      placeholder={mode === "gene" ? "BRCA1" : mode === "chromosomes" ? "chr22" : "chr1:101-200"}
      value={mode === "gene" ? gene ?? "" : region ?? ""}
      oninput={(event) => update(mode === "gene" ? "gene" : "region", event.currentTarget.value)} />
  {/if}
  {#if error}<small id={`${id}-error`}>{error}</small>{/if}
</div>

<style>
  .scope { display: grid; justify-items: start; gap: 7px; }
  input { width: 100%; }
  small { color: var(--c-danger); }
</style>
