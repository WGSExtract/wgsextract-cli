<script lang="ts">
  import { flip } from "svelte/animate";
  import { message } from "../../locale.ts";
  import { sequenceChanges, type SequenceChangeId } from "./sequence-change.ts";

  let selected = $state<SequenceChangeId>("snv");
  const change = $derived(sequenceChanges[selected]);
  const rows = $derived([
    { id: "reference", labelKey: "next.ui.learn.sequence-change.reference-row", columns: change.reference },
    { id: "changed", labelKey: "next.ui.learn.sequence-change.changed-row", columns: change.changed },
  ]);

  function slideDuration() {
    return globalThis.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? 0 : 220;
  }
</script>

<figure class="v2-diagram" data-diagram="sequence-change">
  <h3>{message("next.ui.learn.sequence-change.title")}</h3>
  <p>{message("next.ui.learn.sequence-change.instructions")}</p>
  <div class="choices">
    {#each Object.values(sequenceChanges) as choice (choice.id)}
      <button type="button" class="v2-btn" aria-pressed={selected === choice.id} onclick={() => (selected = choice.id)}>
        {message(choice.labelKey)}
      </button>
    {/each}
  </div>
  <div class="alignment" aria-hidden="true">
    {#each rows as row (row.id)}
      <span class="row-label">{message(row.labelKey)}</span>
      <span class="bases">
        {#each row.columns as column (column.key)}
          <b class:changed={column.changed} class:gap={column.base === "-"} animate:flip={{ duration: slideDuration }}>
            {column.base}
          </b>
        {/each}
      </span>
    {/each}
  </div>
  <div role="status" aria-live="polite" aria-atomic="true">
    <p>{message(change.descriptionKey)}</p>
    <p>
      {message("next.ui.learn.sequence-change.vcf", {
        position: change.vcf.position,
        reference: change.vcf.reference,
        alternate: change.vcf.alternate,
      })}
    </p>
  </div>
  <figcaption>{message("next.ui.learn.sequence-change.caveat")}</figcaption>
</figure>

<style>
  .choices {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .choices button {
    min-height: 44px;
    max-width: 100%;
    white-space: normal;
  }
  button[aria-pressed="true"] {
    border-color: var(--c-accent);
    background: var(--c-surface-2);
    box-shadow: inset 0 -3px var(--c-accent);
  }
  .alignment {
    display: grid;
    grid-template-columns: auto 1fr;
    align-items: center;
    gap: 8px 12px;
    margin-block: 20px;
  }
  .row-label {
    color: var(--c-text-2);
    font-size: 14px;
  }
  .bases {
    display: grid;
    grid-template-columns: repeat(4, 36px);
    gap: 4px;
  }
  .bases b {
    display: grid;
    place-items: center;
    height: 36px;
    border: 1px solid var(--c-border);
    border-radius: 5px;
    background: var(--c-surface-2);
    font-family: monospace;
    font-size: 16px;
    font-weight: 500;
  }
  .bases b.changed {
    border-color: var(--c-accent);
    box-shadow: inset 0 -3px var(--c-accent);
  }
  .bases b.gap {
    border-style: dashed;
    background: transparent;
    color: var(--c-text-2);
  }
</style>
