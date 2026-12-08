<script lang="ts">
  import { onMount, tick } from "svelte";
  import { Check, ChevronLeft, File, Folder } from "@lucide/svelte";
  import { browse, sameBrowseFile, type BrowseEntry, type FolderListing } from "./library-edit.ts";
  import AllowFolderShortcut from "./settings/AllowFolderShortcut.svelte";
  import { text } from "./strings.ts";

  let {
    signal,
    trail,
    selected,
    limit,
    navigate,
    choose,
    chooseAll,
    review,
    heading = $bindable(),
    folderMode,
    locked,
  }: {
    signal: AbortSignal;
    trail: BrowseEntry[];
    selected: BrowseEntry[];
    limit: number;
    navigate: (next: BrowseEntry[]) => void;
    choose: (entry: BrowseEntry) => void;
    chooseAll: (entries: BrowseEntry[]) => void;
    review: () => void;
    heading?: HTMLElement;
    folderMode: boolean;
    locked: boolean;
  } = $props();
  let listing = $state<FolderListing>();
  let pending = $state(true);
  let error = $state(false);
  let attempted: BrowseEntry[] = [];
  const selectable = $derived((listing?.entries ?? []).filter((entry) => entry.file_version));
  const alreadySelected = (entry: BrowseEntry) => selected.some((file) => sameBrowseFile(file, entry));

  async function open(next: BrowseEntry[], focus = true) {
    pending = true;
    error = false;
    attempted = next;
    try {
      listing = await browse(next.at(-1), signal);
      navigate(next);
      if (focus) {
        await tick();
        if (!signal.aborted) heading?.focus();
      }
    } catch {
      if (!signal.aborted) error = true;
    } finally {
      pending = false;
    }
  }

  onMount(() => {
    void open(trail, false);
  });
</script>

<section class="pane" aria-labelledby="browse-genomes" aria-busy={pending}>
  <h2 id="browse-genomes" tabindex="-1" bind:this={heading}>{trail.at(-1)?.name ?? text.allowedFolders}</h2>
  {#if trail.length}
    <button
      class="ui-button"
      data-kind="quiet"
      data-size="small"
      type="button"
      onclick={() => open(trail.slice(0, -1))}
      disabled={pending || locked}
    >
      <ChevronLeft size={16} aria-hidden="true" />{text.parentFolder}
    </button>
  {/if}
  {#if pending}<p role="status">{text.browsing}</p>{/if}
  {#if error}
    <p role="alert">{text.browseFailed}</p>
    <button class="ui-button" type="button" onclick={() => open(attempted)}>{text.retry}</button>
  {/if}
  {#if folderMode && trail.length}<p>{text.addSelected(selected.length, limit)}</p>{/if}
  {#if listing?.entries.length}
    <ul class="entries">
      {#each listing.entries as entry (`${entry.root}/${entry.path}`)}
        <li>
          {#if entry.kind === "directory"}
            <button type="button" disabled={pending || locked} onclick={() => open([...trail, entry])}>
              <Folder size={16} aria-hidden="true" /><span>{entry.name}</span>
            </button>
          {:else}
            {@const checked = alreadySelected(entry)}
            <button
              type="button"
              aria-pressed={checked}
              title={entry.online_only ? text.makeAvailableFirst(entry.name) : undefined}
              disabled={pending || locked || !entry.file_version || (!checked && selected.length >= limit)}
              onclick={() => choose(entry)}
            >
              {#if checked}<Check size={16} aria-hidden="true" />{:else}<File size={16} aria-hidden="true" />{/if}
              <span>{entry.name}</span><small>
                {entry.kind === "unknown" ? text.unknown : entry.kind}{entry.online_only ? ` · ${text.onlineOnly}` : ""}
              </small>
            </button>
          {/if}
        </li>
      {/each}
    </ul>
  {:else if !pending && !error}<p>{trail.length ? text.noBrowseEntries : text.noBrowseRoots}</p>{/if}
  {#if listing?.truncated}<p role="status">{text.browseTruncated}</p>{/if}
  {#if !folderMode || !trail.length}<p role="status">{text.addSelected(selected.length, limit)}</p>{/if}
  <AllowFolderShortcut disabled={pending || locked} {signal} onAllowed={() => open([], true)} />
  <div class="library-actions">
    {#if selectable.length > (folderMode ? 0 : 1)}
      <button
        class="ui-button"
        type="button"
        disabled={pending || locked || selected.length >= limit || selectable.every(alreadySelected)}
        onclick={() => chooseAll(selectable)}
      >
        {text.selectFolderFiles}
      </button>
    {/if}
    <button class="ui-button" type="button" disabled={!selected.length || pending || locked} onclick={review}>
      {text.reviewFiles}
    </button>
  </div>
</section>

<style>
  h2 {
    margin: 0 0 var(--section-heading-gap);
    overflow-wrap: anywhere;
  }
  .entries {
    list-style: none;
    padding: 0;
    border-block: 1px solid var(--c-border);
    max-block-size: 44vh;
    overflow: auto;
  }
  .entries li + li {
    border-top: 1px solid var(--c-border);
  }
  .entries button {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    border: 0;
    background: transparent;
    inline-size: 100%;
    text-align: start;
    color: var(--c-text);
    padding: 0.65rem 0.5rem;
  }
  .entries button:is(:hover, [aria-pressed="true"]):not(:disabled) {
    background: var(--c-surface-2);
  }
  .entries button:focus-visible {
    outline-offset: -2px;
  }
  .entries span {
    flex: 1;
    overflow-wrap: anywhere;
    min-inline-size: 0;
  }
  .entries small {
    color: var(--c-text-2);
  }
  .library-actions {
    flex-wrap: wrap;
  }
</style>
