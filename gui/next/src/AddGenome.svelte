<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { ChevronLeft, Plus } from "@lucide/svelte";
  import AddFilePicker from "./AddFilePicker.svelte";
  import AddIndex from "./AddIndex.svelte";
  import { LibraryError, register, sameBrowseFile, type BrowseEntry, type Registration } from "./library-edit.ts";
  import PersonSuggestions from "./PersonSuggestions.svelte";
  import type { Library, Person } from "./library.ts";
  import { text } from "./strings.ts";

  let { people, initialPerson, initialFile, assignment = false, version, installed, refresh }: {
    people: Person[]; initialPerson?: string; version: string; installed: boolean;
    initialFile?: BrowseEntry; assignment?: boolean;
    refresh: () => Promise<Library | undefined>;
  } = $props();
  type Choice = {
    file: BrowseEntry; personId: string; name: string;
    receipt?: Registration; uncertain?: boolean; reselect?: boolean; error?: string;
  };
  const skip = "skip";
  const limit = 20;
  const scope = new AbortController();
  // Keep the receipt on screen after refreshing a successfully assigned file.
  const startingFile = untrack(() => initialFile);
  const staleAssignment = untrack(() => assignment && !startingFile);
  const key = ({ root, path }: BrowseEntry) => `${root}/${path}`;
  let trail: BrowseEntry[] = $state([]);
  let choices: Choice[] = $state([]);
  let reviewing = $state(false);
  let saving = $state(false);
  let refreshing = $state(false);
  let requiresReview = $state("");
  let refreshFailed = $state(false);
  let reviewHeading = $state<HTMLElement>();
  let selectionVersion = "";
  const unsaved = $derived(choices.filter((choice) => !choice.receipt && !choice.uncertain));
  const wanted = $derived(unsaved.filter(({ personId }) => personId !== skip));
  const added = $derived(choices.filter((choice) => choice.receipt));
  const skipped = $derived(unsaved.length - wanted.length);
  const canSave = $derived(!saving && !refreshing && !requiresReview && wanted.length > 0
    && wanted.every(({ personId, name, reselect }) =>
      !reselect && (personId ? people.some(({ id }) => id === personId) : Boolean(name.trim()))));
  const returnTo = $derived(initialPerson ? `#person/${encodeURIComponent(initialPerson)}` : "#library");

  onMount(() => {
    if (startingFile) {
      choose(startingFile);
      void review();
    }
    return () => scope.abort();
  });

  function choose(file: BrowseEntry, toggle = true) {
    const existing = choices.find((choice) => sameBrowseFile(choice.file, file));
    if (existing) {
      if (toggle && !existing.receipt && !existing.uncertain) choices = choices.filter((choice) => choice !== existing);
    } else if (file.file_version && choices.length < limit) {
      choices.push({ file, personId: initialPerson ?? "", name: "" });
    }
  }

  async function review() {
    selectionVersion ||= version;
    reviewing = true;
    await tick();
    reviewHeading?.focus();
  }

  async function reload() {
    refreshing = true;
    refreshFailed = false;
    try {
      const inventory = await refresh();
      if (!inventory?.version) refreshFailed = true;
      return inventory?.version;
    } finally { refreshing = false; }
  }

  async function refreshReview() {
    const nextVersion = await reload();
    if (!nextVersion) return;
    selectionVersion = nextVersion;
    requiresReview = "";
    for (const choice of unsaved) {
      if (choice.personId && choice.personId !== skip && !people.some(({ id }) => id === choice.personId)) {
        choice.personId = "";
        choice.name = "";
      }
    }
    await tick();
    reviewHeading?.focus();
  }

  function failed(choice: Choice, reason: unknown) {
    const code = reason instanceof LibraryError ? reason.code : undefined;
    if (code === "library_changed") {
      requiresReview = text.libraryChanged;
    } else if (reason instanceof LibraryError && reason.status < 500) {
      choice.reselect = code === "file_changed" || code === "path_not_allowed";
      choice.error = code === "file_changed" ? text.addFileChanged
        : code === "path_not_allowed" ? text.addOutsideScope
        : code === "file_unlisted" ? text.addUnlisted
        : code === "library_read_only" ? text.addReadOnly : text.addFailed;
    } else {
      choice.uncertain = true;
      requiresReview = text.addReviewRequired;
    }
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!canSave) return;
    const batch = [...wanted];
    saving = true;
    try {
      for (const [index, choice] of batch.entries()) {
        choice.error = undefined;
        const name = choice.name.trim();
        const destination = choice.personId ? { person_id: choice.personId } : { name };
        try {
          const receipt = await register(choice.file, destination, selectionVersion, scope.signal);
          if (scope.signal.aborted) return;
          choice.receipt = receipt;
          if (!choice.personId) {
            for (const other of unsaved) {
              if (!other.personId && other.name.trim() === name) other.personId = receipt.person_id;
            }
          }
          if (receipt.version) selectionVersion = receipt.version;
          else if (index + 1 < batch.length) {
            requiresReview = text.addReviewRequired;
            break;
          }
        } catch (reason) {
          if (!scope.signal.aborted) failed(choice, reason);
          break;
        }
      }
      if (!scope.signal.aborted && added.length) await reload();
    } finally { saving = false; }
  }
</script>

<a class="back" href={returnTo}>{initialPerson ? text.backToPerson : text.backToLibrary}</a>
{#if staleAssignment}
  <h1>{text.choosePerson}</h1>
  <p role="status">{text.addFileChanged}</p>
{:else}
<div class="heading"><div><h1>{text.add}</h1><p>{text.addHelp}</p></div></div>
{#if reviewing}
  <section class="pane" aria-labelledby="review-genomes">
    <div class="review-heading">
      <h2 id="review-genomes" tabindex="-1" bind:this={reviewHeading}>{text.reviewFiles}</h2>
      {#if unsaved.length}
        <button class="quiet" type="button" disabled={saving || refreshing} onclick={() => { reviewing = false; }}>
          <ChevronLeft size={16} aria-hidden="true" />{text.changeSelection}
        </button>
      {/if}
    </div>
    <form onsubmit={save}>
      <ol class="review-list">
        {#each choices as choice (key(choice.file))}
          {@const receipt = choice.receipt}
          <li>
            <div class="file-line"><span class="tag">{choice.file.kind}</span><strong>{choice.file.name}</strong></div>
            <p class="file-path">{choice.file.path}</p>
            {#if receipt}
              {@const person = people.find(({ id }) => id === receipt.person_id)}
              {@const file = person?.files.find(({ id }) => id === receipt.file_id)}
              <p>{text.addSaved} <a href={`#person/${encodeURIComponent(receipt.person_id)}`}>{person ? text.openNamedPerson(person.name) : text.openPerson}</a></p>
              {#if installed && file}<AddIndex {file} />{/if}
            {:else if choice.uncertain}
              <p role="alert" class="library-edit-error">{text.addUncertain}</p>
            {:else}
              <div class="assign">
                <label>{text.whoseFile}
                  <select bind:value={choice.personId} disabled={saving || refreshing}>
                    <option value="">{text.newPerson}</option>
                    {#each people as person (person.id)}<option value={person.id}>{person.name}</option>{/each}
                    <option value={skip}>{text.skipFile}</option>
                  </select>
                </label>
                {#if !choice.personId}
                  <label>{text.personName}<input bind:value={choice.name} maxlength="120" required disabled={saving || refreshing} /></label>
                {/if}
              </div>
              {#if choice.personId !== skip}
                {#if choice.file.kind === "VCF" || choice.file.kind === "gVCF"}
                  <PersonSuggestions file={choice.file} {people} saving={saving || refreshing} choosePerson={(id) => { choice.personId = id; }} />
                {/if}
                {#if choice.error}<p role="alert" class="library-edit-error">{choice.error}</p>{/if}
              {/if}
            {/if}
          </li>
        {/each}
      </ol>
      {#if unsaved.filter(({ personId }) => !personId).length > 1}<p class="file-path">{text.addSameName}</p>{/if}
      {#if requiresReview}<p role="alert" class="library-edit-error">{requiresReview}</p>{/if}
      {#if refreshFailed}<p role="alert" class="library-edit-error">{text.addRefreshFailed}</p>{/if}
      <div class="review-footer">
        <p role="status">{text.addSummary(added.length, wanted.length, skipped)}</p>
        {#if requiresReview || refreshFailed}
          <button class="quiet" type="button" disabled={refreshing} onclick={refreshReview}>{text.refreshLibrary}</button>
        {/if}
        {#if wanted.length}
          <button class="primary" type="submit" disabled={!canSave}>
            <Plus size={16} aria-hidden="true" />{saving ? text.adding : text.addCount(wanted.length)}
          </button>
        {:else}
          <a class="quiet" href={returnTo}>{text.done}</a>
        {/if}
      </div>
    </form>
  </section>
{:else}
  <AddFilePicker signal={scope.signal} {trail} selected={choices.map(({ file }) => file)} {limit}
    navigate={(next) => { trail = next; }} choose={(entry) => choose(entry)}
    chooseAll={(entries) => { for (const entry of entries) choose(entry, false); }} {review} />
{/if}
{/if}

<style>
  .pane { max-inline-size: 52rem; }
  h2 { font-size: 1.125rem; }
  .review-heading, .review-footer, .file-line, .assign { display: flex; align-items: center; flex-wrap: wrap; gap: .5rem 1rem; }
  .review-heading, .review-footer { justify-content: space-between; }
  .review-footer p { margin-inline-end: auto; }
  .review-list { list-style: none; padding: 0; border-block: 1px solid var(--c-border); background: var(--c-surface); }
  .review-list li { padding: .85rem 1rem; overflow-wrap: anywhere; }
  .review-list li + li { border-top: 1px solid var(--c-border); }
  .review-list p { margin-block: .4rem; }
  .file-path { color: var(--c-text-2); font-size: .875rem; overflow-wrap: anywhere; }
  .assign { align-items: end; margin-block: .6rem; }
  label { display: grid; gap: .25rem; max-inline-size: 100%; }
  select, input { inline-size: min(100%, 16rem); min-block-size: var(--v2-h); }
  input { padding: 4px 8px; background: var(--c-surface); color: var(--c-text); border: 1px solid var(--c-border-strong); border-radius: var(--r-sm); font: inherit; }
</style>
