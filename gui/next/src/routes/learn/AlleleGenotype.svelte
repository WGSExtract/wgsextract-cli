<script lang="ts">
  import { message } from "../../locale.ts";
  import { deriveAlleleGenotype, type IllustrativeAllele } from "./genotype.ts";

  let copies = $state<[IllustrativeAllele, IllustrativeAllele]>(["A", "G"]);
  const result = $derived(deriveAlleleGenotype(copies[0], copies[1]));
  const choices = [
    { allele: "A", labelKey: "next.ui.learn.alleles.reference-option" },
    { allele: "G", labelKey: "next.ui.learn.alleles.alternate-option" },
  ] as const;
  const copyLabelKeys = ["next.ui.learn.alleles.copy-1", "next.ui.learn.alleles.copy-2"] as const;
</script>

<figure class="v2-diagram" data-diagram="allele-genotype">
  <h3>{message("next.ui.learn.alleles.title")}</h3>
  <p>{message("next.ui.learn.alleles.instructions")}</p>
  <div class="copies">
    {#each copyLabelKeys as labelKey, copy (labelKey)}
      <div class="copy" role="group" aria-labelledby={`allele-copy-${copy}`}>
        <span class="copy-label" id={`allele-copy-${copy}`}>{message(labelKey)}</span>
        <span class="chromosome" aria-hidden="true">
          <i></i><b class:alternate={copies[copy] === "G"}>{copies[copy]}</b><i></i>
        </span>
        <span class="choices">
          {#each choices as choice (choice.allele)}
            <button
              type="button"
              class="v2-btn"
              aria-pressed={copies[copy] === choice.allele}
              onclick={() => (copies[copy] = choice.allele)}
            >
              {message(choice.labelKey)}
            </button>
          {/each}
        </span>
      </div>
    {/each}
  </div>
  <div role="status" aria-live="polite" aria-atomic="true">
    <p>{message("next.ui.learn.alleles.result")} <code>{result.genotype}</code></p>
    <p>{message(result.explanationKey)}</p>
  </div>
  <figcaption>{message("next.ui.learn.alleles.caveat")}</figcaption>
</figure>

<style>
  .copies {
    display: grid;
    gap: 12px;
    margin-block: 16px;
  }
  .copy {
    display: grid;
    grid-template-columns: auto auto 1fr;
    align-items: center;
    gap: 8px 12px;
  }
  .copy-label {
    min-width: 6ch;
    font-weight: 600;
  }
  .chromosome {
    display: inline-flex;
    align-items: center;
  }
  .chromosome i {
    width: 18px;
    height: 2px;
    background: var(--c-text-2);
  }
  .chromosome b {
    display: grid;
    place-items: center;
    width: 32px;
    height: 32px;
    border: 1px solid var(--c-border);
    border-radius: 5px;
    background: var(--c-surface-2);
    font-family: monospace;
    font-size: 16px;
  }
  .chromosome b.alternate {
    border-color: var(--c-accent);
    box-shadow: inset 0 -3px var(--c-accent);
  }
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
  @media (max-width: 480px) {
    .copy {
      grid-template-columns: auto 1fr;
    }
    .choices {
      grid-column: 1 / -1;
    }
  }
</style>
