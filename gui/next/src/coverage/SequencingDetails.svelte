<script lang="ts">
  import type { SavedResult } from "../guided/saved-results-fetch.ts";
  import SexValue from "../components/SexValue.svelte";
  import { message } from "../locale.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import type { CoverageSummary } from "./model.ts";
  import { sequencingGroups } from "./sequencing-details.ts";

  let {
    job,
    summary,
    reference,
    depth,
    estimated = false,
  }: {
    job?: SavedResult;
    summary?: CoverageSummary;
    reference?: string;
    depth?: number | null;
    estimated?: boolean;
  } = $props();
  const groups = $derived(sequencingGroups({ job, summary, reference, depth, estimated }));
</script>

{#if groups.length}
  <section class="sequencing-details" aria-label={message("next.sequencing.section")}>
    <h3>{message("next.sequencing.section")}</h3>
    {#each groups as group (group.label)}
      <div class="group">
        <h4>{group.label}</h4>
        <dl>
          {#each group.facts as fact (fact.label)}
            <div>
              <dt><TermLink term="reads" mode="tooltip" definition={fact.explanation}>{fact.label}</TermLink></dt>
              <dd>
                {#if fact.sex}<SexValue value={fact.value} />{:else}{fact.value}{/if}
              </dd>
            </div>
          {/each}
        </dl>
      </div>
    {/each}
  </section>
{/if}

<style>
  .sequencing-details {
    display: grid;
    gap: 10px;
    min-width: 0;
  }
  h3,
  h4 {
    margin: 0;
    font-size: 14px;
  }
  h4 {
    font-size: 13px;
    color: var(--c-text-2);
    margin-bottom: 4px;
  }
  dl {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 24px;
    margin: 0;
  }
  dl > div {
    min-width: 0;
    max-width: 100%;
  }
  dt {
    font-size: 12px;
  }
  dd {
    margin: 2px 0 0;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
  }
</style>
