<script lang="ts">
  import { formatNumber } from "./locale.ts";
  import { onDestroy } from "svelte";
  import Avatar from "./components/Avatar.svelte";
  import { cancelSuggestion, suggest, type BrowseEntry, type LibrarySuggestion } from "./library-edit.ts";
  import type { Person } from "./library.ts";
  import { text } from "./strings.ts";

  let {
    file,
    people,
    saving,
    choosePerson,
  }: {
    file: BrowseEntry;
    people: Person[];
    saving: boolean;
    choosePerson: (id: string) => void;
  } = $props();
  let current = $state.raw<{ id: string; abort: AbortController }>();
  let report = $state<LibrarySuggestion>();
  let notice = $state("");
  const reason = $derived({
    unsupported_format: text.comparisonUnsupported,
    panel_unavailable: text.comparisonPanel,
    size_limit: text.comparisonSize,
    time_limit: text.comparisonTime,
    cancelled: text.comparisonCancelled,
  });
  const available = $derived(
    report?.matches.flatMap((match) => {
      const person = people.find(({ id }) => id === match.person_id);
      return person ? [{ match, person }] : [];
    }) ?? []
  );

  onDestroy(stop);

  async function compare() {
    const active = { id: crypto.randomUUID(), abort: new AbortController() };
    current = active;
    notice = "";
    report = undefined;
    try {
      const result = await suggest(file, active.id, active.abort.signal);
      if (!active.abort.signal.aborted) report = result;
    } catch {
      if (!active.abort.signal.aborted) notice = text.comparisonFailed;
    } finally {
      if (current === active) current = undefined;
    }
  }

  function stop() {
    if (!current) return;
    const { id, abort } = current;
    current = undefined;
    abort.abort();
    void cancelSuggestion(id).catch(() => {
      /* The worker still has a deadline. */
    });
  }

  function cancel() {
    stop();
    notice = text.comparisonCancelled;
  }
</script>

<div class="comparison">
  {#if file.kind === "VCF"}
    <p>{text.comparisonHelp}</p>
    <button type="button" disabled={saving} onclick={() => (current ? cancel() : void compare())}>
      {current ? text.cancelComparison : text.comparePeople}
    </button>
    <div role="status">
      {#if current}<p>{text.comparisonPending}</p>{/if}
      {#if notice}<p>{notice}</p>{/if}
      {#if report}
        {#if available.length}
          <p><strong>{report.status === "ambiguous" ? text.comparisonAmbiguous : text.comparisonMatch}</strong></p>
        {:else if report.status === "no_match"}<p>{text.comparisonNoMatch}</p>
        {:else}<p>{report.reason ? reason[report.reason] : text.comparisonInsufficient}</p>{/if}
        {#if report.incomplete}<p>{text.comparisonIncomplete}</p>{/if}
      {/if}
    </div>
    {#if available.length}
      <ul>
        {#each available as { match, person } (person.id)}
          <li>
            <button
              type="button"
              class="suggestion-choice"
              disabled={saving}
              onclick={() => {
                choosePerson(person.id);
                notice = text.choseSuggestedPerson(person.name);
              }}
            >
              <Avatar {person} size={64} class="suggestion-avatar" />
              <span>{text.chooseSuggestedPerson(person.name)}</span>
            </button>
            <p>
              {text.comparisonEvidence(
                formatNumber(match.relatedness, { maximumFractionDigits: 2 }),
                formatNumber(match.shared_sites),
                formatNumber(match.chromosomes),
                formatNumber(match.opposing_genotypes)
              )}
            </p>
          </li>
        {/each}
      </ul>
      <p>{text.comparisonLimitations}</p>
    {/if}
  {:else}
    <p>{text.comparisonUnsupported}</p>
  {/if}
</div>

<style>
  .comparison {
    min-inline-size: 0;
    max-inline-size: 65ch;
    color: var(--c-text-2);
  }
  .comparison p {
    margin: 0.45rem 0;
    font-size: 0.875rem;
    overflow-wrap: anywhere;
  }
  .comparison p:first-child {
    margin-block-start: 0;
  }
  .comparison ul {
    margin-block: 0.5rem;
    border-block: 1px solid var(--c-border);
    padding: 0;
    list-style: none;
  }
  .comparison li {
    padding-block: 0.5rem;
  }
  .comparison li + li {
    border-top: 1px solid var(--c-border);
  }
  .comparison li p {
    margin-block-end: 0;
    font-variant-numeric: tabular-nums;
  }
  .comparison button {
    max-inline-size: 100%;
    min-block-size: var(--v2-h);
    padding: 0.25rem 0.65rem;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--r-sm);
    background: var(--c-surface);
    color: var(--c-text);
    font: inherit;
    text-align: start;
    white-space: normal;
    overflow-wrap: anywhere;
  }
  .comparison button:not(:disabled):hover {
    background: var(--c-surface-2);
  }
  .suggestion-choice {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .suggestion-choice :global(.suggestion-avatar) {
    width: 22px;
    height: 22px;
    font-size: 11px;
    font-weight: 650;
  }
  .comparison [role="status"]:not(:empty) {
    margin-block-start: 0.5rem;
  }
</style>
