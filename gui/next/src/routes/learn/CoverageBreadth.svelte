<script lang="ts">
  import { message } from "../../locale.ts";
  import { coveragePresets, type CoveragePresetId } from "./coverage-presets.ts";

  let selected = $state<CoveragePresetId>("wgs");
  const preset = $derived(coveragePresets[selected]);
</script>

<figure class="v2-diagram" data-diagram="coverage-breadth">
  <h3>{message("next.ui.learn.coverage.title")}</h3>
  <p>{message("next.ui.learn.coverage.instructions")}</p>
  <div class="presets">
    {#each Object.values(coveragePresets) as choice (choice.id)}
      <button type="button" class="v2-btn" aria-pressed={selected === choice.id} onclick={() => (selected = choice.id)}>
        {message(choice.labelKey)}
      </button>
    {/each}
  </div>
  <div class="bars" aria-hidden="true">
    {#each preset.bars as height, index (index)}
      <span style:height={`${height}%`}></span>
    {/each}
  </div>
  <div role="status" aria-live="polite" aria-atomic="true">
    <p>{message(preset.descriptionKey)}</p>
    <p>{message("next.ui.learn.coverage.breadth", { breadth: preset.illustrativeBreadth })}</p>
  </div>
  <figcaption>{message("next.ui.learn.coverage.caveat")}</figcaption>
</figure>

<style>
  .presets {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .presets button {
    min-height: 44px;
    max-width: 100%;
    white-space: normal;
  }
  button[aria-pressed="true"] {
    border-color: var(--c-accent);
    background: var(--c-surface-2);
    box-shadow: inset 0 -3px var(--c-accent);
  }
  .bars {
    display: grid;
    grid-template-columns: repeat(24, minmax(0, 1fr));
    align-items: end;
    gap: 3px;
    height: 140px;
    margin-block: 20px;
    border-bottom: 1px solid var(--c-text-2);
  }
  .bars > span {
    background: var(--c-accent);
    border-radius: 3px 3px 0 0;
  }
</style>
