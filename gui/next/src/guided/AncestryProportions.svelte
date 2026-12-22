<script lang="ts">
  import Segmented from "../components/Segmented.svelte";
  import { message } from "../locale.ts";
  import AncestryBar from "./AncestryBar.svelte";
  import GuidedRun from "./GuidedRun.svelte";
  import { ancestryRows, percent, reportedPopulations } from "./ancestry.ts";
  import { ancestryColour } from "./ancestry-colours.ts";
  import type { AncestryRun } from "./ancestry-jobs.ts";
  import { jobLink, type Parameters } from "./operations.ts";
  import type { ResultLookup, SavedResult } from "./saved-results.svelte.ts";

  let {
    kit,
    lookup,
    saved,
    metrics,
    details,
    params,
    runs,
  }: {
    kit: boolean;
    lookup: ResultLookup;
    saved?: SavedResult;
    metrics?: Record<string, unknown>;
    details?: Record<string, unknown>;
    params?: Parameters;
    runs: Map<string, AncestryRun>;
  } = $props();
  let level = $state<"7" | "12" | "regions">("7");
  const views = $derived(
    (
      [
        ["7", message("next.guided.ancestry.continental"), ancestryRows(metrics ?? {}, 7)],
        ["12", message("next.guided.ancestry.regional"), ancestryRows(metrics ?? {}, 12)],
        ["regions", message("next.guided.ancestry.regions"), ancestryRows(metrics ?? {}, "regions")],
      ] as const
    ).filter(([, , shown]) => shown.length)
  );
  // The chosen view, or the first one this result has.
  const rows = $derived((views.find(([value]) => value === level) ?? views[0])?.[2] ?? []);
  const hasIntervals = $derived(rows.some(({ interval }) => interval.length === 2));
  const evidence = $derived(
    [
      typeof metrics?.ancestry_sites === "number"
        ? typeof metrics.ancestry_sites_available === "number"
          ? message("next.guided.ancestry.sitesAvailable", {
              used: metrics.ancestry_sites,
              available: metrics.ancestry_sites_available,
            })
          : message("next.guided.ancestry.sitesUsed", { used: metrics.ancestry_sites })
        : "",
      typeof metrics?.ancestry_reference_version === "string" || typeof metrics?.ancestry_reference_version === "number"
        ? message("next.guided.ancestry.panelVersion", { version: String(metrics.ancestry_reference_version) })
        : "",
      typeof metrics?.ancestry_confidence === "string" && metrics.ancestry_confidence
        ? message("next.guided.ancestry.confidence", { confidence: metrics.ancestry_confidence })
        : "",
    ].filter(Boolean)
  );
</script>

<section class="guided-section" aria-labelledby="guided-proportions">
  <div class="guided-flex ancestry-heading">
    <h2 id="guided-proportions">{message("next.ui.guided.ancestryProportions.ancestry-proportions")}</h2>
    {#if views.length > 1 && views[0]}
      <Segmented
        label={message("next.ui.guided.ancestryProportions.level-of-detail")}
        options={views.map(([value, label]) => ({ value, label }))}
        value={views.some(([value]) => value === level) ? level : views[0][0]}
        change={(value: typeof level) => {
          level = value;
        }}
      />
    {/if}
  </div>
  <div class="sheet">
    <div class="ancestry-chart-pad">
      {#if rows.length}<AncestryBar {rows} />{/if}
      <p>
        <strong>{message("next.ui.guided.ancestryProportions.not-an-ethnicity")}</strong>
        {message("next.ui.guided.ancestryProportions.these-are-shares-of-reference-populations")}
        {#if kit}<strong>{message("next.ui.guided.ancestryProportions.from-a-kit")}</strong>
          {message("next.ui.guided.ancestryProportions.it-reads-fewer-sites-than-a")}{/if}
      </p>
      {#if metrics?.synthetic_preview === true}<small>
          {message("next.ui.guided.ancestryProportions.synthetic-preview-result")}
        </small>{/if}
      {#if rows.length}
        <p>{hasIntervals ? message("next.context.ancestryInterval") : message("next.context.ancestryNoIntervals")}</p>
      {:else}
        <p role="status">
          {metrics
            ? message("next.context.ancestryNoProportions")
            : lookup.state === "ready"
              ? message("next.context.ancestryNoSaved")
              : message("next.context.ancestryNotLoaded")}
        </p>
      {/if}
    </div>
    {#if rows.length}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll a wide proportions table.) -->
      <div
        class="table-scroll"
        tabindex="0"
        role="region"
        aria-label={message("next.ui.guided.ancestryProportions.ancestry-proportions-table")}
      >
        <table class="data-table guided-proportions">
          <thead>
            <tr>
              <th>{message("next.ui.guided.ancestryProportions.component")}</th><th class="num">
                {message("next.ui.guided.ancestryProportions.share")}
              </th>
              {#if hasIntervals}<th>{message("next.ui.guided.ancestryProportions.interval")}</th>{/if}
              <th>
                {message("next.ui.guided.ancestryProportions.carried-most-by")}
              </th>
            </tr>
          </thead>
          <tbody>
            {#each rows as row (row.key)}
              {@const color = ancestryColour(row.key)}
              <tr>
                <th scope="row">
                  <span class="ancestry-swatch" style:background-color={color} aria-hidden="true"></span>{row.label}
                </th>
                <td class="num">{percent.format(row.share)}</td>
                {#if hasIntervals}
                  <td>
                    {#if row.interval.length === 2}
                      {@const [lower, upper] = row.interval}
                      <div class="ancestry-interval">
                        <span class="interval-plot" aria-hidden="true">
                          <span
                            class="interval-share"
                            style:inline-size={`${row.share * 100}%`}
                            style:background-color={color}
                          ></span>
                          <span
                            class="interval-range"
                            style:inset-inline-start={`${lower * 100}%`}
                            style:inline-size={`${(upper - lower) * 100}%`}
                          ></span>
                        </span>
                        <span>{percent.format(lower)}–{percent.format(upper)}</span>
                      </div>
                    {:else}
                      {message("next.ui.guided.ancestryProportions.not-reported")}
                    {/if}
                  </td>
                {/if}
                <td>
                  {reportedPopulations(details, row.key).join(", ") ||
                    message("next.ui.guided.ancestryProportions.not-reported")}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
    <div class="proportions-actions">
      {#if evidence.length}<p class="guided-note">{evidence.join(" · ")}</p>{/if}
      {#if saved}
        <p class="guided-note">
          <a class="ui-button" data-kind="primary" href={jobLink(saved.id)}>
            {message("next.ui.guided.ancestryProportions.view-saved-ancestry-result")}
          </a>
        </p>
        <details class="lineage-run">
          <summary>{message("next.ui.guided.ancestryProportions.run-again")}</summary>
          <GuidedRun
            op="ancestry/admixture"
            {params}
            {runs}
            label={message("next.ui.guided.ancestryProportions.estimate-ancestry-proportions-again")}
          />
        </details>
      {:else}
        <GuidedRun
          op="ancestry/admixture"
          {params}
          {runs}
          label={message("next.ui.guided.ancestryProportions.estimate-ancestry-proportions")}
        />
      {/if}
    </div>
  </div>
</section>

<style>
  .proportions-actions {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3) var(--sp-4);
  }
  .proportions-actions > :global(.guided-run),
  .proportions-actions > .guided-note {
    margin: 0;
  }
  .table-scroll + .proportions-actions {
    border-block-start: 1px solid var(--c-border);
  }
  .guided-proportions {
    min-inline-size: 30rem;
  }
</style>
