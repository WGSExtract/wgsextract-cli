<script lang="ts">
  import { JobRequestError, type JobsApi } from "../jobs/api.ts";
  import { message } from "../locale.ts";
  import ChromosomeDepth from "./ChromosomeDepth.svelte";
  import SequencingDetails from "./SequencingDetails.svelte";
  import type { SavedResult } from "../guided/saved-results-fetch.ts";
  import { formatPercent, gapLabel, type CoverageOutcome } from "./model.ts";

  let { id, api, job }: { id: string; api: JobsApi; job?: SavedResult } = $props();
  let outcome = $state<CoverageOutcome>();
  let error = $state<"stale" | "unavailable">();
  $effect(() => {
    const request = new AbortController();
    void api
      .coverage(id, request.signal)
      .then((result) => {
        if (!request.signal.aborted) outcome = result;
      })
      .catch((failure: unknown) => {
        if (!request.signal.aborted)
          error =
            failure instanceof JobRequestError && failure.code === "coverage_source_unverified"
              ? "stale"
              : "unavailable";
      });
    return () => request.abort();
  });
</script>

<section class="job-section" aria-label={message("next.coverage.outcome")}>
  <h2>{message("next.coverage.outcome")}</h2>
  <div class="job-sheet sheet-pad coverage-outcome">
    {#if outcome}
      {@const { summary, bands } = outcome}
      <p class="scope">
        {summary.scope === "region"
          ? summary.region
            ? message("next.coverage.region", { region: summary.region })
            : message("next.coverage.selectedRegion")
          : message(summary.scope === "whole_file" ? "next.coverage.wholeFile" : "next.coverage.targets")}
        · {message(summary.sampled ? "next.coverage.sampled" : "next.coverage.measured")}
      </p>
      {#if summary.depth_method}<p>
          {message(
            summary.depth_method === "read_counts" ? "next.coverage.countMethod" : "next.coverage.depthSampleMethod"
          )}
        </p>{/if}
      {#if summary.breadth_method}<p>
          {message(summary.breadth_method === "exact" ? "next.coverage.exactBreadth" : "next.coverage.sampleBreadth")}
        </p>{/if}
      {#if summary.depth_method || summary.breadth_method}<p>{gapLabel(summary.n_gaps_excluded)}</p>{/if}
      <SequencingDetails {summary} {job} />
      <ChromosomeDepth {summary} />
      {#if bands}
        <div>
          <h3>{message("next.coverage.bands")}</h3>
          <p>
            {message("next.coverage.bandMethod")}
            {#if !(summary.depth_method || summary.breadth_method) || summary.n_gaps_excluded === undefined || bands.n_gaps_excluded === undefined || summary.n_gaps_excluded !== bands.n_gaps_excluded}
              · {gapLabel(bands.n_gaps_excluded)}
            {/if}
          </p>
          {#if bands.rows.length}
            <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the coverage bands.) -->
            <div
              class="coverage-table table-scroll"
              role="region"
              aria-label={message("next.coverage.bands")}
              tabindex="0"
            >
              <table>
                <caption class="visually-hidden">{message("next.coverage.bands")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{message("next.coverage.chromosome")}</th>
                    {#each ["0×", "1–3×", "4–7×", "8+×"] as band (band)}
                      <th scope="col">{band}</th>
                    {/each}
                  </tr>
                </thead>
                <tbody>
                  {#each bands.rows as row (row.name)}
                    <tr>
                      <th scope="row">{row.name}</th>
                      {#each row.fractions as share, index (index)}
                        <td>{formatPercent(share * 100)}</td>
                      {/each}
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          {:else}
            <p>{message("next.coverage.noBandBases")}</p>
          {/if}
        </div>
      {:else if outcome.bands_unavailable}
        <p>{message("next.coverage.bandsUnavailable")}</p>
      {/if}
    {:else if error}
      <p role="status">{message(error === "stale" ? "next.coverage.stale" : "next.coverage.unavailable")}</p>
    {:else}
      <p role="status">{message("next.coverage.loading")}</p>
    {/if}
  </div>
</section>

<style>
  .coverage-outcome {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }
  .coverage-outcome p {
    margin: 0;
    color: var(--c-text-2);
  }
  .coverage-outcome .scope {
    color: var(--c-text);
    font-weight: 650;
  }
  h3 {
    font-size: 14px;
    margin-block: 8px 2px;
  }
</style>
