<script lang="ts">
  import type { Draft } from "./schema.ts";

  let { id, description, region, gene, chromosomes, disabled, update }: {
    id: string; description?: string; region?: Draft; gene?: Draft; chromosomes: boolean; disabled: boolean;
    update: (name: "region" | "gene", value: string) => void;
  } = $props();
  type Mode = "whole" | "chromosomes" | "gene" | "coordinates";
  let selected = $state<Mode>();
  const mode = $derived(selected ?? (gene ? "gene" : region ? "coordinates" : "whole"));
  const options = $derived([
    { key: "whole" as const, label: "Whole genome" },
    ...(chromosomes ? [{ key: "chromosomes" as const, label: "Chromosomes" }] : []),
    ...(gene !== undefined ? [{ key: "gene" as const, label: "A gene" }] : []),
    { key: "coordinates" as const, label: "Type it" },
  ]);
  function choose(mode: Mode) {
    selected = mode;
    if (mode === "whole" || mode === "gene") update("region", "");
    if (gene !== undefined && mode !== "gene") update("gene", "");
  }
</script>

<div class="scope">
  <div class="recipe-segments" role="group" aria-labelledby={`${id}-label`} aria-describedby={description}>
    {#each options as option, index (option.key)}
      <button id={index === 0 ? id : undefined} type="button" aria-pressed={mode === option.key}
        {disabled} onclick={() => choose(option.key)}>{option.label}</button>
    {/each}
  </div>
  {#if mode !== "whole"}
    <label class="visually-hidden" for={`${id}-${mode}`}>{mode === "gene" ? "Gene symbol" : mode === "chromosomes" ? "Chromosome names" : "Region coordinates"}</label>
    <input id={`${id}-${mode}`} class="tool-input" {disabled} aria-describedby={description}
      placeholder={mode === "gene" ? "BRCA1" : mode === "chromosomes" ? "chr22" : "chr1:101-200"}
      value={mode === "gene" ? gene ?? "" : region ?? ""}
      oninput={(event) => update(mode === "gene" ? "gene" : "region", event.currentTarget.value)} />
  {/if}
</div>

<style>
  .scope { display: grid; justify-items: start; gap: 7px; }
  input { width: 100%; }
</style>
