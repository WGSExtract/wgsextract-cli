<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ChevronLeft, File, Folder, Plus } from "@lucide/svelte";
  import { browse, LibraryError, register, type BrowseEntry, type FolderListing } from "./library-edit.ts";
  import PersonSuggestions from "./PersonSuggestions.svelte";
  import type { Person } from "./library.ts";
  import { text } from "./strings.ts";

  let { people, initialPerson, version, added, refresh }: {
    people: Person[]; initialPerson?: string; version: string; added: (id: string) => Promise<void>; refresh: () => void;
  } = $props();
  const scope = new AbortController();
  let trail: BrowseEntry[] = $state([]);
  let list: FolderListing | undefined = $state();
  let selected: BrowseEntry | undefined = $state();
  let personId = $state("");
  let name = $state("");
  let saving = $state(false);
  let error = $state("");
  let stale = $state(false);
  let fileChanged = $state(false);
  let pending = $state(false);
  let attempted: BrowseEntry[] = [];
  let folderHeading = $state<HTMLElement>();
  let fileHeading = $state<HTMLElement>();
  let selectionVersion = "";

  async function open(next: BrowseEntry[], focus = true) {
    pending = true;
    error = "";
    attempted = next;
    try {
      list = await browse(next.at(-1), scope.signal);
      trail = next;
      if (focus) {
        await tick();
        folderHeading?.focus();
      }
    } catch {
      if (!scope.signal.aborted) error = text.browseFailed;
    } finally { pending = false; }
  }

  onMount(() => {
    personId = initialPerson ?? "";
    void open([], false);
    return () => scope.abort();
  });

  async function choose(entry: BrowseEntry) {
    if (entry.kind === "directory") return open([...trail, entry]);
    if (!entry.file_version) {
      error = text.addFailed;
      return;
    }
    selected = entry;
    selectionVersion = version;
    error = "";
    await tick();
    fileHeading?.focus();
  }

  async function chooseDifferentFile() {
    selected = undefined;
    error = "";
    if (fileChanged) {
      fileChanged = false;
      await open(trail, false);
    }
    await tick();
    folderHeading?.focus();
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!selected || saving || stale || fileChanged || (!personId && !name.trim())) return;
    saving = true;
    error = "";
    try {
      const { person_id } = await register(selected, personId ? { person_id: personId } : { name: name.trim() }, selectionVersion, scope.signal);
      await added(person_id);
    } catch (reason) {
      if (scope.signal.aborted) return;
      const code = reason instanceof LibraryError ? reason.code : undefined;
      stale = code === "library_changed";
      fileChanged = code === "file_changed";
      error = stale ? text.libraryChanged : fileChanged ? text.addFileChanged : code === "file_unlisted" ? text.addUnlisted : text.addFailed;
    } finally { saving = false; }
  }
</script>

<a class="back" href={initialPerson ? `#person/${encodeURIComponent(initialPerson)}` : "#library"}>{text.backToLibrary}</a>
<div class="heading"><div><h1>{text.add}</h1><p>{text.addHelp}</p></div></div>
{#if selected}
  <section class="pane" aria-labelledby="selected-genome">
    <button class="back" type="button" disabled={saving || stale} onclick={chooseDifferentFile}>
      <ChevronLeft size={16} aria-hidden="true" />{text.chooseDifferentFile}
    </button>
    <h2 id="selected-genome" tabindex="-1" bind:this={fileHeading}>{selected.name}</h2>
    <p><span class="tag">{selected.kind}</span></p>
    <form onsubmit={save}>
      <label>{text.whoseFile}
        <select bind:value={personId} disabled={saving}>
          <option value="">{text.newPerson}</option>
          {#each people as person (person.id)}<option value={person.id}>{person.name}</option>{/each}
        </select>
      </label>
      <PersonSuggestions file={selected} {people} {saving} choosePerson={(id) => { personId = id; }} />
      {#if !personId}<label>{text.personName}<input bind:value={name} maxlength="120" required disabled={saving} /></label>{/if}
      {#if error}<p role="alert">{error}</p>{/if}
      {#if stale}
        <button class="primary" type="button" onclick={refresh}>{text.refreshLibrary}</button>
      {:else}
        <button class="primary" type="submit" disabled={saving || fileChanged || (!personId && !name.trim())}>
          <Plus size={16} aria-hidden="true" />{saving ? text.adding : text.addFile}
        </button>
      {/if}
    </form>
  </section>
{:else}
  <section class="pane" aria-labelledby="browse-genomes" aria-busy={pending}>
    <h2 id="browse-genomes" tabindex="-1" bind:this={folderHeading}>{trail.at(-1)?.name ?? text.allowedFolders}</h2>
    {#if trail.length}
      <button class="back" type="button" onclick={() => open(trail.slice(0, -1))} disabled={pending}>
        <ChevronLeft size={16} aria-hidden="true" />{text.parentFolder}
      </button>
    {/if}
    {#if pending}<p role="status">{text.browsing}</p>{/if}
    {#if error}
      <p role="alert">{error}</p><button type="button" onclick={() => open(attempted)}>{text.retry}</button>
    {/if}
    {#if list?.entries.length}
      <ul class="entries">
        {#each list.entries as entry (`${entry.root}/${entry.path}`)}
          <li>
            <button type="button" disabled={pending} onclick={() => choose(entry)}>
              {#if entry.kind === "directory"}<Folder size={17} aria-hidden="true" />{:else}<File size={17} aria-hidden="true" />{/if}
              <span>{entry.name}</span>
              {#if entry.kind !== "directory"}<small>{entry.kind}</small>{/if}
            </button>
          </li>
        {/each}
      </ul>
    {:else if !pending && !error}<p>{trail.length ? text.noBrowseEntries : text.noBrowseRoots}</p>{/if}
    {#if list?.truncated}<p role="status">{text.browseTruncated}</p>{/if}
  </section>
{/if}

<style>
  .pane { max-inline-size: 45rem; }
  h2 { font-size: 1.125rem; overflow-wrap: anywhere; }
  p { max-inline-size: 65ch; }
  .entries { list-style: none; padding: 0; border-block: 1px solid var(--c-border); }
  .entries li + li { border-top: 1px solid var(--c-border); }
  .entries button, button.back { display: flex; align-items: center; gap: .5rem; border: none; background: transparent; }
  .entries button { inline-size: 100%; text-align: start; color: var(--c-text); padding: .65rem .5rem; }
  .entries button:not(:disabled):hover { background: var(--c-surface-2); }
  .entries button:focus-visible { outline-offset: -2px; }
  .entries span { flex: 1; overflow-wrap: anywhere; min-inline-size: 0; }
  .entries small { color: var(--c-text-2); }
  button.back { padding: .25rem 0; }
  button.back:not(:disabled):hover { text-decoration: underline; }
  form, label { display: grid; gap: .5rem; justify-items: start; }
  form { gap: 1rem; }
  select, input { max-inline-size: min(100%, 22rem); min-block-size: var(--v2-h); }
  input { padding: 4px 8px; background: var(--c-surface); color: var(--c-text); border: 1px solid var(--c-border-strong); border-radius: var(--r-sm); font: inherit; }
  .primary:not(:disabled):hover { background: var(--v2-act-hover); }
</style>
