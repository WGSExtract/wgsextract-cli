<script lang="ts">
  import LibraryLimitNotice from "./LibraryLimitNotice.svelte";
  import { tick } from "svelte";
  import { Check, FolderOpen, Plus, Search, X } from "@lucide/svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { message, plural } from "../locale.ts";
  import { text } from "../strings.ts";
  import Avatar from "./Avatar.svelte";
  import {
    buildLibrarySourceGroups,
    fileDisplayFacts,
    pickerCaseRequest,
    resolvePickerCaseMatch,
    type EvaluatedLibraryFile,
    type LibrarySourceChoice,
  } from "./library-source-picker.ts";

  let {
    open = $bindable(false),
    people,
    unassigned,
    accepts,
    allowNeedsFix = false,
    selectedPersonId,
    selectedPath,
    title,
    onSelect,
    onBrowseDisk,
    onClose,
  }: {
    open: boolean;
    people?: readonly Person[];
    unassigned?: readonly GenomeFile[];
    accepts: (file: GenomeFile) => boolean;
    allowNeedsFix?: boolean;
    selectedPersonId?: string;
    selectedPath?: string;
    title?: string;
    onSelect: (choice: LibrarySourceChoice) => void;
    onBrowseDisk?: () => void;
    onClose?: () => void;
  } = $props();

  const id = $props.id();
  const titleId = `${id}-title`;
  const searchId = `${id}-search`;
  const catalog = useLibraryCatalog();
  const { remote } = desktopLocation();

  let dialog: HTMLDialogElement;
  let searchInput = $state<HTMLInputElement>();
  let opener: HTMLElement | undefined;
  let skipFocusRestore = false;
  let query = $state("");
  let showUnavailable = $state(false);

  const activePeople = $derived(people ?? catalog.people());
  const activeUnassigned = $derived(unassigned ?? catalog.unassigned());
  const loading = $derived(people === undefined && unassigned === undefined && catalog.loading());

  const caseRequest = $derived(
    open && !remote()
      ? pickerCaseRequest(
          activePeople,
          activeUnassigned,
          selectedPath,
          selectedPersonId,
          catalog.pickerScope(),
          catalog.workspaceRevision()
        )
      : undefined
  );
  let caseResult = $state.raw<{
    request: typeof caseRequest;
    match: Awaited<ReturnType<typeof resolvePickerCaseMatch>>;
  }>();
  $effect(() => {
    const request = caseRequest;
    if (!request) return;
    const controller = new AbortController();
    void resolvePickerCaseMatch(request, controller.signal).then((match) => {
      if (!controller.signal.aborted) caseResult = { request, match };
    });
    return () => controller.abort();
  });

  const view = $derived(
    buildLibrarySourceGroups({
      people: activePeople,
      unassigned: activeUnassigned,
      accepts,
      allowNeedsFix,
      selectedPersonId,
      selectedPath,
      caseMatch: caseResult && caseResult.request === caseRequest ? caseResult.match : undefined,
      query,
      showUnavailable,
    })
  );

  const heading = $derived(title ?? message("next.ui.components.librarySourcePicker.title"));
  const canBrowseDisk = $derived(Boolean(onBrowseDisk) && !remote());
  const hasAnyEntries = $derived(activePeople.length > 0 || activeUnassigned.length > 0);
  const canToggleUnavailable = $derived(view.unavailableCount > 0 && view.selectableCount > 0);

  $effect(() => {
    if (!dialog) return;
    if (remote()) {
      if (dialog.open) dialog.close();
      if (open) open = false;
      return;
    }
    if (open && !dialog.open) {
      opener = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
      skipFocusRestore = false;
      query = "";
      showUnavailable = false;
      dialog.showModal();
      void tick().then(() => {
        if (dialog.open) searchInput?.focus();
      });
    } else if (!open && dialog.open) {
      dialog.close();
    }
  });

  function closeDialog() {
    if (dialog?.open) dialog.close();
    else open = false;
  }

  function handleDialogClose() {
    open = false;
    onClose?.();
    if (!skipFocusRestore && opener?.isConnected) opener.focus();
    skipFocusRestore = false;
  }

  function handleBackdropClick(event: MouseEvent) {
    if (event.target === dialog) closeDialog();
  }

  function pick(person: Person | undefined, entry: EvaluatedLibraryFile) {
    if (!entry.selectable || !entry.path) return;
    const choice: LibrarySourceChoice = { person, file: entry.file, path: entry.path };
    closeDialog();
    onSelect(choice);
  }

  function browseDisk() {
    skipFocusRestore = true;
    closeDialog();
    onBrowseDisk?.();
  }

  function fileCountLabel(count: number) {
    return plural(
      {
        one: "next.ui.components.librarySourcePicker.file-count.one",
        other: "next.ui.components.librarySourcePicker.file-count.other",
      },
      count
    );
  }
</script>

<dialog
  bind:this={dialog}
  class="library-source-dialog"
  aria-labelledby={titleId}
  onclose={handleDialogClose}
  onclick={handleBackdropClick}
>
  {#if open}
    <header class="source-picker-header">
      <h2 id={titleId}>{heading}</h2>
      <button
        type="button"
        class="ui-button"
        data-kind="quiet"
        data-size="small"
        aria-label={message("next.ui.components.librarySourcePicker.close")}
        onclick={closeDialog}
      >
        <X size={16} aria-hidden="true" />
      </button>
    </header>

    {#if hasAnyEntries}
      <div class="source-picker-controls">
        <div class="inventory-search source-picker-search">
          <Search size={16} aria-hidden="true" class="source-picker-search-icon" />
          <label class="visually-hidden" for={searchId}>
            {message("next.ui.components.librarySourcePicker.search-label")}
          </label>
          <input
            bind:this={searchInput}
            id={searchId}
            type="search"
            bind:value={query}
            placeholder={message("next.ui.components.librarySourcePicker.search-placeholder")}
            autocomplete="off"
            spellcheck="false"
          />
          {#if query}
            <button
              type="button"
              class="ui-button"
              data-kind="quiet"
              data-size="small"
              aria-label={message("next.ui.components.librarySourcePicker.clear-search")}
              onclick={() => {
                query = "";
                searchInput?.focus();
              }}
            >
              <X size={16} aria-hidden="true" />
            </button>
          {/if}
        </div>
        {#if canToggleUnavailable}
          <label class="source-picker-toggle">
            <input type="checkbox" bind:checked={showUnavailable} />
            <span>
              {message("next.ui.components.librarySourcePicker.show-unavailable", { count: view.unavailableCount })}
            </span>
          </label>
        {/if}
      </div>
    {/if}

    <div class="source-picker-body">
      <LibraryLimitNotice />
      {#if loading}
        <p class="source-picker-empty" role="status">{text.loading}</p>
      {:else if !hasAnyEntries}
        <div class="source-picker-empty">
          <p role="status">
            {message(
              catalog.truncated()
                ? "next.library.limit.notListed"
                : "next.ui.components.librarySourcePicker.empty-library"
            )}
          </p>
          <a class="ui-button" data-size="small" href="/next/add" onclick={closeDialog}>
            <Plus size={16} aria-hidden="true" />
            {message("next.ui.components.librarySourcePicker.add-to-library")}
          </a>
        </div>
      {:else if view.groups.length === 0}
        <div class="source-picker-empty">
          <p role="status">
            {message(
              catalog.truncated() ? "next.library.limit.notListed" : "next.ui.components.librarySourcePicker.no-matches"
            )}
          </p>
        </div>
      {:else}
        {#each view.groups as group (group.id)}
          {@const groupHeadingId = `${id}-${group.id}`}
          {@const markGroupCurrent = group.selected && !group.files.some((entry) => entry.selected)}
          <section class="source-picker-group" class:current={markGroupCurrent} aria-labelledby={groupHeadingId}>
            <div class="source-picker-group-head">
              {#if group.person}
                <Avatar person={group.person} size={64} class="source-picker-avatar" />
              {:else}
                <span class="source-picker-unassigned-icon" aria-hidden="true">
                  <FolderOpen size={16} />
                </span>
              {/if}
              <div class="source-picker-group-meta">
                <h3 id={groupHeadingId}>{group.label}</h3>
                <span class="source-picker-group-count">
                  {group.selectableCount > 0
                    ? fileCountLabel(group.selectableCount)
                    : message("next.ui.components.librarySourcePicker.no-compatible-files")}
                </span>
              </div>
              {#if markGroupCurrent}
                <span class="tag" data-kind="plain">
                  {message("next.ui.components.librarySourcePicker.current")}
                </span>
              {/if}
            </div>
            {#if group.files.length > 0}
              <ul class="source-picker-files" role="list">
                {#each group.files as entry (entry.file.id)}
                  {@const facts = fileDisplayFacts(entry.file)}
                  <li>
                    <button
                      type="button"
                      class="source-picker-file"
                      class:selected={entry.selected}
                      disabled={!entry.selectable}
                      aria-pressed={entry.selected || undefined}
                      onclick={() => pick(group.person, entry)}
                    >
                      <span class="tag">{entry.file.tag}</span>
                      <span class="source-picker-file-main">
                        <code class="source-picker-filename"><bdi>{entry.file.name}</bdi></code>
                        {#if facts.length > 0}
                          <span class="source-picker-facts">{facts.join(" · ")}</span>
                        {/if}
                        {#if !entry.selectable && entry.reason}
                          <small class="source-picker-reason">{entry.reason}</small>
                        {:else if entry.issue}
                          <small class="source-picker-warning">{entry.issue}</small>
                        {/if}
                      </span>
                      {#if entry.selected}
                        <span class="source-picker-check">
                          <Check size={16} aria-hidden="true" />
                          <span class="visually-hidden">
                            {message("next.ui.components.librarySourcePicker.selected")}
                          </span>
                        </span>
                      {/if}
                    </button>
                  </li>
                {/each}
              </ul>
            {/if}
          </section>
        {/each}
      {/if}
    </div>

    <footer class="source-picker-footer">
      {#if canBrowseDisk}
        <button type="button" class="ui-button push-start" onclick={browseDisk}>
          <FolderOpen size={16} aria-hidden="true" />
          {message("next.ui.components.librarySourcePicker.browse-computer")}
        </button>
      {/if}
      <button type="button" class="ui-button" onclick={closeDialog}>{text.cancel}</button>
    </footer>
  {/if}
</dialog>

<style>
  .library-source-dialog {
    width: min(620px, calc(100% - var(--sp-6)));
    max-block-size: min(760px, calc(100dvh - var(--dev-build-bar-height, 0px) - 32px));
    padding: 0;
    border: 1px solid var(--c-border);
    border-radius: var(--r-lg);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    overflow: hidden;
  }
  .library-source-dialog[open] {
    display: flex;
    flex-direction: column;
  }
  .library-source-dialog::backdrop {
    background: var(--c-overlay);
  }
  .source-picker-header {
    flex: none;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-3);
    padding: var(--sp-4) var(--sp-5);
    border-bottom: 1px solid var(--c-border);
  }
  .source-picker-header h2 {
    margin: 0;
    font-size: var(--fs-xl);
    line-height: var(--lh-tight);
    overflow-wrap: anywhere;
  }
  .source-picker-controls {
    flex: none;
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3) var(--sp-5);
    border-bottom: 1px solid var(--c-border);
    background: var(--c-surface-2);
  }
  .source-picker-search {
    display: flex;
    align-items: center;
    gap: var(--sp-2);
    inline-size: 100%;
    min-height: var(--v2-h);
    padding: 0 var(--sp-2);
  }
  .source-picker-search:focus-within {
    outline: 2px solid var(--c-focus);
    outline-offset: -1px;
  }
  .source-picker-search :global(.source-picker-search-icon) {
    flex: none;
    color: var(--c-text-3);
  }
  .source-picker-search input {
    flex: 1;
    min-width: 0;
    color: var(--c-text);
    font: inherit;
  }
  .source-picker-search input[type="search"] {
    border: 0;
    background: transparent;
    padding: var(--sp-1) 0;
  }
  .source-picker-search input[type="search"]:focus {
    outline: none;
  }
  .source-picker-search input[type="search"]::-webkit-search-cancel-button {
    -webkit-appearance: none;
  }
  .source-picker-toggle {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-2);
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    cursor: pointer;
    width: fit-content;
  }
  .source-picker-toggle input {
    accent-color: var(--v2-act);
  }
  .source-picker-body {
    flex: 1 1 auto;
    min-height: 0;
    overflow-y: auto;
    overscroll-behavior: contain;
    padding: var(--sp-3) var(--sp-5);
    display: flex;
    flex-direction: column;
    gap: var(--sp-3);
  }
  .source-picker-empty {
    flex: none;
    display: grid;
    justify-items: start;
    gap: var(--sp-3);
    padding: var(--sp-4) 0;
    color: var(--c-text-2);
  }
  .source-picker-empty p {
    margin: 0;
  }
  .source-picker-group {
    flex: none;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r-lg);
    background: var(--c-surface);
    overflow: hidden;
  }
  .source-picker-group.current {
    border-color: var(--v2-act);
  }
  .source-picker-group-head {
    display: flex;
    align-items: center;
    gap: var(--sp-3);
    padding: var(--sp-2) var(--sp-3);
    background: var(--c-surface-2);
    border-bottom: 1px solid var(--c-border);
  }
  .source-picker-group-head :global(.source-picker-avatar) {
    width: 32px;
    height: 32px;
  }
  .source-picker-unassigned-icon {
    display: inline-grid;
    place-items: center;
    flex: none;
    width: 32px;
    height: 32px;
    border-radius: 50%;
    background: var(--c-surface-3);
    color: var(--c-text-2);
  }
  .source-picker-group-meta {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px var(--sp-2);
  }
  .source-picker-group-meta h3 {
    margin: 0;
    font-size: var(--fs-md);
    font-weight: 650;
    overflow-wrap: anywhere;
  }
  .source-picker-group-count {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
  .source-picker-files {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .source-picker-files li + li {
    border-top: 1px solid var(--c-border);
  }
  .source-picker-file {
    display: flex;
    align-items: center;
    gap: var(--sp-3);
    width: 100%;
    min-height: 48px;
    padding: var(--sp-2) var(--sp-3);
    border: 0;
    background: transparent;
    color: var(--c-text);
    font: inherit;
    text-align: start;
    cursor: pointer;
  }
  .source-picker-file:not(:disabled):hover {
    background: var(--c-surface-2);
  }
  .source-picker-file:focus-visible {
    outline: 2px solid var(--c-focus);
    outline-offset: -2px;
  }
  .source-picker-file.selected {
    background: color-mix(in srgb, var(--c-info-soft) 65%, var(--c-surface));
  }
  .source-picker-file:disabled {
    opacity: 0.65;
    cursor: not-allowed;
  }
  .source-picker-file-main {
    flex: 1;
    min-width: 0;
    display: grid;
    gap: 2px;
  }
  .source-picker-filename {
    font-size: var(--fs-sm);
    font-weight: 600;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .source-picker-facts {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    overflow-wrap: anywhere;
  }
  .source-picker-reason,
  .source-picker-warning {
    font-size: var(--fs-xs);
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  .source-picker-check {
    flex: none;
    display: inline-flex;
    align-items: center;
    color: var(--v2-act);
  }
  .source-picker-footer {
    flex: none;
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: var(--sp-2);
    padding: var(--sp-3) var(--sp-5);
    border-top: 1px solid var(--c-border);
  }
  .source-picker-footer .push-start {
    margin-inline-end: auto;
  }
  @media (max-width: 600px) {
    .source-picker-header,
    .source-picker-controls,
    .source-picker-body,
    .source-picker-footer {
      padding-inline: var(--sp-4);
    }
  }
</style>
