<script lang="ts">
  import { onMount } from "svelte";
  import { ChevronLeft, File, Folder, Plus } from "@lucide/svelte";
  import { browse, register, suggest, type BrowseEntry, type FolderListing, type Suggestion } from "./library-edit.ts";
  import type { Person } from "./library.ts";
  import { text } from "./strings.ts";

  let { people, initialPerson, added }: {
    people: Person[]; initialPerson?: string; added: (id: string) => Promise<void>;
  } = $props();
  const scope = new AbortController();
  let trail: BrowseEntry[] = $state([]);
  let list: FolderListing | undefined = $state();
  let selected: BrowseEntry | undefined = $state();
  let personId = $state("");
  let name = $state("");
  let checking = $state(false);
  let saving = $state(false);
  let feedback: Suggestion | undefined = $state();
  let error = $state("");
  let pending = $state(false);

  async function open(next: BrowseEntry[]) {
    pending = true;
    error = "";
    try {
      list = await browse(next.at(-1), scope.signal);
      trail = next;
    } catch {
      if (!scope.signal.aborted) error = text.browseFailed;
    } finally { pending = false; }
  }

  onMount(() => {
    personId = initialPerson ?? "";
    void open([]);
    return () => scope.abort();
  });

  async function check() {
    if (!selected) return;
    checking = true;
    error = "";
    try { feedback = await suggest(selected, scope.signal); }
    catch { if (!scope.signal.aborted) error = text.suggestionFailed; }
    finally { checking = false; }
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!selected || saving) return;
    saving = true;
    error = "";
    try {
      const { person_id } = await register(selected, personId ? { person_id: personId } : { name: name.trim() }, scope.signal);
      await added(person_id);
    } catch {
      if (!scope.signal.aborted) error = text.addFailed;
    } finally { saving = false; }
  }
</script>

<a class="back" href={initialPerson ? `#person/${encodeURIComponent(initialPerson)}` : "#library"}>{text.back}</a>
<div class="heading"><div><h1>{text.add}</h1><p>{text.addHelp}</p></div></div>
{#if error}<p role="alert">{error}</p>{/if}
{#if selected}
  <section class="pane" aria-labelledby="selected-genome">
    <button class="back" type="button" disabled={saving || checking} onclick={() => { selected = undefined; feedback = undefined; error = ""; }}>
      <ChevronLeft size={16} aria-hidden="true" />{text.chooseDifferentFile}
    </button>
    <h2 id="selected-genome">{selected.name}</h2>
    <p>{selected.kind}</p>
    <form onsubmit={save}>
      <label>{text.whoseFile}
        <select bind:value={personId} disabled={saving}>
          <option value="">{text.newPerson}</option>
          {#each people as person (person.id)}<option value={person.id}>{person.name}</option>{/each}
        </select>
      </label>
      {#if !personId}<label>{text.personName}<input bind:value={name} maxlength="120" required disabled={saving} /></label>{/if}
      {#if selected.kind === "VCF"}
        <div class="match">
          <button type="button" disabled={checking || saving} onclick={check}>{checking ? text.checkingMatch : text.checkMatch}</button>
          {#if feedback}
            <p role="status">{text.matchStatus[feedback.status]} {feedback.incomplete ? text.matchIncomplete : ""}</p>
            {#each feedback.matches as match (match.person_id)}
              {@const person = people.find((item) => item.id === match.person_id)}
              {#if person}
                <button type="button" disabled={saving} onclick={() => { personId = person.id; }}>
                  {text.chooseMatch(person.name, match.shared_sites)}
                </button>
              {/if}
            {/each}
          {/if}
        </div>
      {/if}
      <button class="primary" type="submit" disabled={saving || checking || (!personId && !name.trim())}>
        <Plus size={16} aria-hidden="true" />{saving ? text.adding : text.addFile}
      </button>
    </form>
  </section>
{:else}
  <section class="pane" aria-labelledby="browse-genomes" aria-busy={pending}>
    <h2 id="browse-genomes">{trail.at(-1)?.name ?? text.allowedFolders}</h2>
    {#if trail.length}
      <button class="back" type="button" onclick={() => open(trail.slice(0, -1))} disabled={pending}>
        <ChevronLeft size={16} aria-hidden="true" />{text.parentFolder}
      </button>
    {/if}
    {#if pending}<p role="status">{text.browsing}</p>{/if}
    {#if list?.entries.length}
      <ul class="entries">
        {#each list.entries as entry (`${entry.root}/${entry.path}`)}
          <li>
            <button type="button" disabled={pending} onclick={() => entry.kind === "directory" ? open([...trail, entry]) : (selected = entry)}>
              {#if entry.kind === "directory"}<Folder size={17} aria-hidden="true" />{:else}<File size={17} aria-hidden="true" />{/if}
              <span>{entry.name}</span>
              {#if entry.kind !== "directory"}<small>{entry.kind}</small>{/if}
            </button>
          </li>
        {/each}
      </ul>
    {:else if !pending && !error}<p>{text.noBrowseEntries}</p>{/if}
    {#if list?.truncated}<p role="status">{text.browseTruncated}</p>{/if}
  </section>
{/if}

<style>
  .pane { max-inline-size: 45rem; }
  h2 { overflow-wrap: anywhere; }
  .entries { list-style: none; padding: 0; border-top: 1px solid var(--v2-line); }
  .entries li { border-bottom: 1px solid var(--v2-line); }
  .entries button { width: 100%; justify-content: flex-start; text-align: start; border: 0; padding-block: .7rem; }
  .entries span { flex: 1; overflow-wrap: anywhere; min-inline-size: 0; }
  form, label { display: grid; gap: .5rem; justify-items: start; }
  form { gap: 1rem; }
  select, input { max-inline-size: min(100%, 22rem); }
  .match { display: grid; gap: .35rem; justify-items: start; }
</style>
