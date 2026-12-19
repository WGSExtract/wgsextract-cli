<script lang="ts">
  import { message } from "../../locale.ts";
  import { deriveGenotypeSupport } from "./genotype.ts";

  let referenceReads = $state(5);
  let alternateReads = $state(5);
  const support = $derived(deriveGenotypeSupport(referenceReads, alternateReads));
</script>

<figure class="v2-diagram" data-diagram="genotype-support">
  <h3>{message("next.ui.learn.genotype.title")}</h3>
  <p>{message("next.ui.learn.genotype.instructions")}</p>
  <div class="controls">
    <label>
      {message("next.ui.learn.genotype.reference-reads")}
      <input type="range" min="0" max="12" step="1" bind:value={referenceReads} />
      <span>{referenceReads}</span>
    </label>
    <label>
      {message("next.ui.learn.genotype.alternate-reads")}
      <input type="range" min="0" max="12" step="1" bind:value={alternateReads} />
      <span>{alternateReads}</span>
    </label>
  </div>
  <div class="read-support" aria-hidden="true">
    {#each [{ count: referenceReads, base: "A" }, { count: alternateReads, base: "G" }] as allele (allele.base)}
      <div class="reads" class:alternate={allele.base === "G"}>
        {#each Array.from({ length: allele.count }, (_value, index) => index) as index (index)}
          <span>{allele.base}<i></i></span>
        {/each}
      </div>
    {/each}
  </div>
  <div role="status" aria-live="polite" aria-atomic="true">
    <p>
      {message("next.ui.learn.genotype.support", {
        reference: referenceReads,
        alternate: alternateReads,
        total: support.total,
      })}
    </p>
    <p>{message("next.ui.learn.genotype.result")} <code>{support.genotype}</code></p>
    <p>{message(support.explanationKey)}</p>
  </div>
  <figcaption>{message("next.ui.learn.genotype.caveat")}</figcaption>
</figure>

<style>
  .controls {
    display: grid;
    gap: 12px;
  }
  label {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  input {
    flex: 1 1 140px;
    min-width: 0;
    accent-color: var(--c-accent);
    min-height: 44px;
  }
  label > span {
    min-width: 2ch;
    font-variant-numeric: tabular-nums;
  }
  .read-support {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 16px;
    margin-block: 16px;
  }
  .reads {
    display: grid;
    align-content: start;
    gap: 3px;
  }
  .reads > span {
    display: flex;
    align-items: center;
    gap: 8px;
    font-family: monospace;
  }
  i {
    flex: 1;
    height: 6px;
    border: 1px solid var(--c-border);
    background: var(--c-accent);
    border-radius: 3px;
  }
  .alternate i {
    background: var(--c-text-2);
  }
</style>
