<script lang="ts">
  import type { SavedResult } from "../guided/saved-results-fetch.ts";
  import SexValue from "../components/SexValue.svelte";
  import { message } from "../locale.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import type { CoverageSummary } from "./model.ts";
  import { sequencingGroups } from "./sequencing-details.ts";

  let {
    job,
    originJob,
    showSex = true,
    showReference = true,
    summary,
    reference,
    depth,
    estimated = false,
    collapsed = false,
  }: {
    job?: SavedResult;
    originJob?: SavedResult;
    showSex?: boolean;
    showReference?: boolean;
    summary?: CoverageSummary;
    reference?: string;
    depth?: number | null;
    estimated?: boolean;
    collapsed?: boolean;
  } = $props();
  const groups = $derived(
    sequencingGroups({ job, originJob, showSex, showReference, summary, reference, depth, estimated })
  );
</script>

{#snippet panel()}
  <section class="sequencing-details" aria-label={message("next.sequencing.section")}>
    <h3 class:visually-hidden={collapsed}>{message("next.sequencing.section")}</h3>
    {#each groups as group (group.label)}
      <div class="group">
        <h4>{group.label}</h4>
        <dl>
          {#each group.facts as fact (fact.label)}
            <div>
              <dt>
                {#if fact.term}<TermLink
                    term={fact.term}
                    mode={fact.term === "reference" && !fact.explanation ? "link" : "tooltip"}
                    definition={fact.explanation}
                  >
                    {fact.label}
                  </TermLink>{:else}{fact.label}{/if}
              </dt>
              <dd>
                {#if fact.sex}<SexValue value={fact.value} />{:else}{fact.value}{/if}
              </dd>
            </div>
          {/each}
        </dl>
      </div>
    {/each}
  </section>
{/snippet}

{#if groups.length}
  {#if collapsed}
    <details>
      <summary>{message("next.sequencing.section")}</summary>
      {@render panel()}
    </details>
  {:else}
    {@render panel()}
  {/if}
{/if}

<style>
  summary {
    width: fit-content;
    font-size: 13px;
    color: var(--c-text-2);
    cursor: pointer;
  }
  details .sequencing-details {
    margin-block-start: 10px;
  }
  @media (max-width: 800px), (pointer: coarse) {
    summary {
      min-block-size: var(--touch-target);
      align-content: center;
    }
  }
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
