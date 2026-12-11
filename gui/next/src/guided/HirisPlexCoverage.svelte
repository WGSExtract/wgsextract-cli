<script lang="ts">
  import { formatList, message } from "../locale.ts";
  import { hirisplexCoverage } from "./hirisplex-s.ts";

  let { result }: { result: Parameters<typeof hirisplexCoverage>[0] } = $props();
  const coverage = $derived(hirisplexCoverage(result));
  const heading = $props.id();
</script>

{#if coverage}
  <section class="marker-coverage" aria-labelledby={heading}>
    <h2 id={heading}>{message("next.guided.hirisplex.coverage")}</h2>
    <ul>
      <li>{message("next.guided.hirisplex.called", { called: coverage.called, total: coverage.total })}</li>
      <li>
        <span>{message("next.guided.hirisplex.missing", { count: coverage.missing.length })}</span>
        {#if coverage.missing.length}<div><bdi>{formatList(coverage.missing)}</bdi></div>{/if}
      </li>
      <li>
        <span>{message("next.guided.hirisplex.low", { count: coverage.low.length })}</span>
        {#if coverage.low.length}<div><bdi>{formatList(coverage.low)}</bdi></div>{/if}
      </li>
    </ul>
  </section>
{/if}

<style>
  ul {
    margin-block: 0;
    padding-inline-start: var(--sp-5);
    overflow-wrap: anywhere;
  }
  li + li {
    margin-block-start: var(--sp-1);
  }
</style>
