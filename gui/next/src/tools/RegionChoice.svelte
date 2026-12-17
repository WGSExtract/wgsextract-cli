<script lang="ts">
  import { message } from "../locale.ts";
  import Segmented from "../components/Segmented.svelte";
  import type { Draft } from "./schema.ts";
  import type { RegionMode } from "./recipes.ts";

  let {
    id,
    description,
    value,
    allowGene,
    allowBed,
    mode,
    allowWhole,
    singleRegion = false,
    error,
    disabled,
    update,
    choose,
  }: {
    id: string;
    description?: string;
    value?: Draft;
    allowGene: boolean;
    allowBed: boolean;
    mode: RegionMode;
    allowWhole: boolean;
    singleRegion?: boolean;
    error?: string;
    disabled: boolean;
    choose: (mode: RegionMode) => void;
    update: (value: string) => void;
  } = $props();
  const inputId = $derived(mode === "gene" ? "tool-field-gene" : id);
  const help = $derived([description, error ? `${id}-error` : undefined].filter(Boolean).join(" ") || undefined);
  const options = $derived([
    ...(allowWhole ? [{ value: "whole" as const, label: message("next.ui.tools.regionChoice.whole-genome") }] : []),
    {
      value: "chromosomes" as const,
      label: singleRegion
        ? message("next.ui.tools.regionChoice.chromosome")
        : message("next.ui.tools.regionChoice.chromosomes"),
    },
    ...(allowGene ? [{ value: "gene" as const, label: message("next.ui.tools.regionChoice.a-gene") }] : []),
    { value: "coordinates" as const, label: message("next.ui.tools.regionChoice.type-it") },
    ...(allowBed ? [{ value: "bed" as const, label: message("next.ui.tools.regionChoice.bed-panel") }] : []),
  ]);
</script>

<div class="scope">
  <Segmented label={message("next.ui.tools.regionChoice.region")} {options} value={mode} change={choose} {disabled} />
  {#if mode !== "whole" && mode !== "bed"}
    <label class="visually-hidden" for={inputId}>
      {mode === "gene"
        ? message("next.ui.tools.regionChoice.gene-symbol")
        : mode === "chromosomes"
          ? singleRegion
            ? message("next.ui.tools.regionChoice.chromosome-name")
            : message("next.ui.tools.regionChoice.chromosome-names")
          : message("next.ui.tools.regionChoice.region-coordinates")}
    </label>
    <input
      id={inputId}
      class="tool-input"
      {disabled}
      aria-describedby={help}
      aria-invalid={Boolean(error)}
      aria-required="true"
      placeholder={mode === "gene"
        ? message("next.ui.tools.regionChoice.brca1")
        : mode === "chromosomes"
          ? "chr22"
          : "chr1:101-200"}
      value={value ?? ""}
      oninput={(event) => update(event.currentTarget.value)}
    />
  {/if}
  {#if error}<small id={`${id}-error`}>{error}</small>{/if}
</div>

<style>
  .scope {
    display: grid;
    justify-items: start;
    gap: 7px;
  }
  input {
    width: 100%;
  }
  small {
    color: var(--c-danger);
  }
</style>
