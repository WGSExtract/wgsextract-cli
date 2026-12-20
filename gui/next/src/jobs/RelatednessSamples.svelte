<script lang="ts">
  import SexValue from "../components/SexValue.svelte";
  import Avatar from "../components/Avatar.svelte";
  import type { Person } from "../library.ts";
  import { formatNumber, message } from "../locale.ts";
  import type { RelatednessSample } from "./relatedness.ts";

  let {
    checks,
  }: {
    checks: (RelatednessSample & {
      name?: string;
      person?: Pick<Person, "id" | "name" | "avatar">;
      recorded?: RelatednessSample["recordedSex"];
    })[];
  } = $props();
  const hasAncestry = $derived(checks.some(({ population }) => population));
  const title = $derived(message("next.relatedness.sampleChecks"));

  function sexLabel(sex: RelatednessSample["sex"]) {
    if (sex === "male") return message("next.ui.tools.libraryPedigree.male");
    if (sex === "female") return message("next.ui.tools.libraryPedigree.female");
    return "—";
  }

  function populationLabel(population: string) {
    switch (population) {
      case "AFR":
        return message("next.relatedness.populationAfr");
      case "AMR":
        return message("next.relatedness.populationAmr");
      case "EAS":
        return message("next.relatedness.populationEas");
      case "EUR":
        return message("next.relatedness.populationEur");
      case "SAS":
        return message("next.relatedness.populationSas");
      default:
        return population;
    }
  }
</script>

<h3>{title}</h3>
<!-- svelte-ignore a11y_no_noninteractive_tabindex (keyboard scrolling for wide evidence tables) -->
<div class="sheet table-scroll" role="region" tabindex="0" aria-label={title}>
  <table class="data-table">
    <thead>
      <tr>
        <th scope="col">{message("next.relatedness.sample")}</th>
        <th scope="col">{message("next.relatedness.inferredSex")}</th>
        <th scope="col">{message("next.ui.tools.libraryPedigree.recorded-sex")}</th>
        <th scope="col" class="num">{message("next.relatedness.genotyped")}</th>
        <th scope="col" class="num">{message("next.coverage.meanDepth")}</th>
        {#if hasAncestry}<th scope="col">{message("next.relatedness.ancestry")}</th>{/if}
      </tr>
    </thead>
    <tbody>
      {#each checks as sample (sample.id)}
        <tr>
          <th scope="row">
            <span class="sample-cell">
              {#if sample.person}<Avatar person={sample.person} size={64} class="sample-avatar" />{/if}
              <span>
                {sample.name ?? sample.id}
                {#if sample.name && sample.name !== sample.id}<small>{sample.id}</small>{/if}
              </span>
            </span>
          </th>
          <td><SexValue value={sample.sex} label={sexLabel(sample.sex)} /></td>
          <td>
            <SexValue value={sample.recorded} label={sexLabel(sample.recorded)} />
            {#if sample.sex && sample.recorded && sample.sex !== sample.recorded}
              <small><strong>{message("next.relatedness.sexMismatch")}</strong></small>
            {/if}
          </td>
          <td class="num">{sample.sites === undefined ? "—" : formatNumber(sample.sites)}</td>
          <td class="num">
            {sample.depth === undefined ? "—" : `${formatNumber(sample.depth, { maximumFractionDigits: 1 })}×`}
          </td>
          {#if hasAncestry}
            <td>
              {sample.population ? populationLabel(sample.population) : "—"}
              {#if sample.population && sample.probability !== undefined}
                <small>
                  {message("next.relatedness.ancestryProbability", {
                    probability: formatNumber(sample.probability, { style: "percent", maximumFractionDigits: 1 }),
                  })}
                </small>
              {/if}
            </td>
          {/if}
        </tr>
      {/each}
    </tbody>
  </table>
</div>

<style>
  h3 {
    margin: var(--sp-2) 0 0;
  }
  td,
  th {
    vertical-align: top;
    font-variant-numeric: tabular-nums;
  }
  tbody th {
    color: var(--c-text);
    min-inline-size: 10rem;
    overflow-wrap: break-word;
  }
  .sample-cell {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .sample-cell :global(.sample-avatar) {
    width: 20px;
    height: 20px;
    font-size: 10px;
    font-weight: 650;
  }
  .data-table {
    min-inline-size: 36rem;
  }
  small {
    display: block;
    color: var(--c-text-2);
  }
</style>
