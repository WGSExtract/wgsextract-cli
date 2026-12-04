<script lang="ts">
  import type { Snippet } from "svelte";
  import { jobHref } from "../jobs/format.ts";
  import type { BatchOutcome } from "./run.svelte.ts";
  import { batchText as t } from "./strings.ts";

  let { outcomes, succeeded, action }: { outcomes: BatchOutcome[]; succeeded: number; action?: Snippet<[BatchOutcome]> } = $props();
  const wording = { waiting: "Checking", queued: "Queued", running: "Running", succeeded: "Finished", failed: "Couldn't finish", uncertain: "Submission unconfirmed" };
</script>

<details class="batch-outcomes">
  <summary>Batch results · {succeeded} of {outcomes.length} finished</summary>
  <ul>
    {#each outcomes as outcome (outcome.item.id)}
      <li>
        <div>
          <strong class="filename">{outcome.item.label}</strong>
          <div>{outcome.item.person ? `${outcome.item.person.name} · ` : ""}{wording[outcome.state]}</div>
          {#if outcome.reason}<div>{outcome.reason}</div>{/if}
        </div>
        {#if outcome.jobId}
          {@const result = outcome.state === "succeeded" && outcome.item.resultHref}
          <a href={result ? result(outcome.jobId) : jobHref(outcome.jobId)}>{result ? t.viewResult : "View job"}</a>
        {/if}
        {@render action?.(outcome)}
      </li>
    {/each}
  </ul>
</details>

<style>
  .batch-outcomes { margin-block: 0 var(--sp-4); }
  summary { cursor: pointer; }
  ul { padding: 0; margin: 6px 0 0; list-style: none; }
  li { border-block-start: 1px solid var(--c-border); padding-block: 6px; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; }
  li > div { flex: 1 1 35ch; overflow-wrap: anywhere; }
  li > div > div { color: var(--c-text-2); }
</style>
