<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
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
  <h2 id="guided-reference-evidence">{message("next.ui.guided.ancestryEvidence.reference-evidence-and-confidence")}</h2>
  <div class="sheet sheet-pad ancestry-evidence">
    {#if kit}
      <p class="guided-note">
        {message("next.context.kitScope")}
        <a href={learnHref("sequencing", "sample")}>{message("next.context.kitLesson")}</a>
      </p>
    {:else}
      <p class="guided-note">
        {message("next.ui.guided.ancestryEvidence.a-site-missing-from-a-variant")}
        <a href="/next/learn/variants">
          {message("next.ui.guided.ancestryEvidence.learn-how-to-read-variant-evidence")}
        </a>.
      </p>
    {/if}
    {#if counts.length}
      <details class="guided-disclosure">
        <summary>{message("next.ui.guided.ancestryEvidence.evidence-reported-for-missing-variant-sites")}</summary>
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col">{message("next.ui.guided.ancestryEvidence.evidence-state")}</th><th
                scope="col"
                class="num"
              >
                {message("next.ui.guided.ancestryEvidence.sites")}
              </th>
            </tr>
          </thead>
          <tbody>
            {#each counts as { label, count } (label)}
              <tr><th scope="row">{label}</th><td class="num">{formatNumber(count)}</td></tr>
            {/each}
          </tbody>
        </table>
      </details>
    {:else if metrics}
      <p class="guided-note">
        {message("next.ui.guided.ancestryEvidence.no-reference-evidence-breakdown-was-reported")}
      </p>
    {/if}
  </div>
</section>
