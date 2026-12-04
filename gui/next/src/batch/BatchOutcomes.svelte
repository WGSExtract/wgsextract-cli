<script lang="ts">
  import { untrack, type Snippet } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import { jobHref } from "../jobs/format.ts";
  import { resultHeadline } from "../jobs/result-headline.ts";
  import { lookupJob } from "../tools/api.ts";
  import type { BatchOutcome } from "./run.svelte.ts";
  import { batchText as t } from "./strings.ts";

  let { outcomes, succeeded, action }: { outcomes: BatchOutcome[]; succeeded: number; action?: Snippet<[BatchOutcome]> } = $props();
  const wording = { waiting: "Checking", queued: "Queued", running: "Running", succeeded: "Finished", failed: "Couldn't finish",
    uncertain: "Submission unconfirmed", cancelled: t.cancelled };
  const headlines = new SvelteMap<string, string | undefined>();
  let expanded = $state(false);
  $effect(() => {
    if (!expanded) return;
    const finished = outcomes.filter(({ state, jobId, item }) => state === "succeeded" && jobId && item.resultHref);
    const controller = new AbortController();
    void (async () => {
      for (const { jobId, job } of finished) {
        if (controller.signal.aborted) return;
        if (!jobId || untrack(() => headlines.has(jobId))) continue;
        const headline = resultHeadline(job);
        const saved = headline ? undefined : await lookupJob(jobId,
          AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)])).catch(() => undefined);
        if (!controller.signal.aborted && (headline || (saved?.id === jobId && saved.op === job?.op && saved.status === "succeeded"))) {
          headlines.set(jobId, headline ?? resultHeadline(saved));
        }
      }
    })();
    return () => controller.abort();
  });
</script>

<details class="batch-outcomes" ontoggle={(event) => { expanded = event.currentTarget.open; }}>
  <summary>Batch results · {succeeded} of {outcomes.length} finished</summary>
  <ul>
    {#each outcomes as outcome (outcome.item.id)}
      <li>
        <div>
          <strong class="filename">{outcome.item.label}</strong>
          <div>{outcome.item.person ? `${outcome.item.person.name} · ` : ""}{wording[outcome.state]}</div>
          {#if outcome.state === "succeeded" && outcome.jobId && headlines.get(outcome.jobId)}
            <div><bdi>{headlines.get(outcome.jobId)}</bdi></div>
          {/if}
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
