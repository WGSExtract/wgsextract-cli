<script lang="ts">
  import { message } from "../locale.ts";
  import { learnHref } from "../routes/learn/routes.ts";

  let { metrics, kit = false }: { metrics?: Record<string, unknown>; kit?: boolean } = $props();
  const states = {
    callable_reference: "Callable reference",
    low_quality_reference: "Low-quality reference",
    uncovered: "Uncovered",
    filtered: "Filtered",
    no_call: "No call",
    not_assessed: "Not assessed",
    variant: "Variant",
  };
  const counts = $derived(
    Object.entries(states).flatMap(([state, label]) => {
      const count = metrics?.[`ancestry_missing_sites_${state}`];
      return typeof count === "number" && Number.isSafeInteger(count) && count >= 0 ? [{ label, count }] : [];
    })
  );
</script>

<section class="guided-section" aria-labelledby="guided-reference-evidence">
  <h2 id="guided-reference-evidence">Reference evidence and confidence</h2>
  {#if kit}
    <p class="guided-note">
      {message("next.context.kitScope")}
      <a href={learnHref("sequencing", "sample")}>{message("next.context.kitLesson")}</a>
    </p>
  {:else}
    <p class="guided-note">
      A site missing from a variant-only VCF is not a confirmed reference call. A gVCF can record reference evidence for
      sites without variants. <a href="#learn/variants">Learn how to read variant evidence</a>.
    </p>
  {/if}
  {#if counts.length}
    <details class="guided-more">
      <summary>Evidence reported for missing variant sites</summary>
      <table class="sheet data-table">
        <thead><tr><th scope="col">Evidence state</th><th scope="col" class="num">Sites</th></tr></thead>
        <tbody>
          {#each counts as { label, count } (label)}
            <tr><th scope="row">{label}</th><td class="num">{count.toLocaleString()}</td></tr>
          {/each}
        </tbody>
      </table>
    </details>
  {:else if metrics}
    <p class="guided-note">No reference-evidence breakdown was reported for this result.</p>
  {/if}
</section>
