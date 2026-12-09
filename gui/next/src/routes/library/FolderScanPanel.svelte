<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ChevronLeft, Folder, FolderSearch, Plus } from "@lucide/svelte";
  import type { Library, Person } from "../../library.ts";
  import {
    browse,
    LibraryError,
    register,
    scanFolderTree,
    type BrowseEntry,
    type FolderListing,
  } from "../../library-edit.ts";
  import { message, plural } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import { personHref } from "./model.ts";
  import ScanProposalCard from "./ScanProposalCard.svelte";
  import {
    actionableDrafts,
    activeDrafts,
    applyImportReceipt,
    buildProposalDrafts,
    dismissedDrafts,
    isDraftReady,
    mergeProposalDrafts,
    pendingProposalFiles,
    proposalIdentity,
    reconcileScanResult,
    selectedActionableDrafts,
    type ProposalDraft,
    type ScanResult,
  } from "./scan-model.ts";

  let {
    signal,
    people,
    version,
    locked,
    refresh,
    close,
    onBusyChange,
    heading = $bindable(),
  }: {
    signal: AbortSignal;
    people: Person[];
    version: string;
    locked: boolean;
    refresh: () => Promise<Library | undefined>;
    close: () => void;
    onBusyChange?: (busy: boolean) => void;
    heading?: HTMLElement;
  } = $props();

  const panelScope = new AbortController();
  const requestSignal = panelScope.signal;

  let trail = $state<BrowseEntry[]>([]);
  let listing = $state<FolderListing>();
  let browsing = $state(true);
  let browseError = $state(false);
  let attemptedBrowse: BrowseEntry[] = [];

  let scanning = $state(false);
  let scanError = $state("");
  let scanTarget = $state<BrowseEntry>();
  let scanResult = $state<ScanResult>();
  let drafts = $state<ProposalDraft[]>([]);
  let proposalsHeading = $state<HTMLElement>();

  let importing = $state(false);
  let refreshing = $state(false);
  let requiresReview = $state("");
  let refreshFailed = $state(false);
  let selectionVersion = $state("");
  let importedCount = $state(0);
  let importedPeople = $state<string[]>([]);

  const directories = $derived((listing?.entries ?? []).filter((entry) => entry.kind === "directory"));
  const visible = $derived(activeDrafts(drafts));
  const dismissed = $derived(dismissedDrafts(drafts));
  const allActionable = $derived(actionableDrafts(drafts));
  const selectedActionable = $derived(selectedActionableDrafts(drafts));
  const selectedFiles = $derived(
    selectedActionable.reduce((sum, draft) => sum + pendingProposalFiles(draft).length, 0)
  );
  const allPendingFiles = $derived(allActionable.reduce((sum, draft) => sum + pendingProposalFiles(draft).length, 0));
  const panelBusy = $derived(browsing || scanning || importing || refreshing);
  const busy = $derived(locked || panelBusy);
  const canImportSelected = $derived(
    !busy &&
      !requiresReview &&
      selectedActionable.length > 0 &&
      selectedActionable.every((draft) => isDraftReady(draft, people))
  );
  const canImportAll = $derived(
    !busy && !requiresReview && allActionable.length > 0 && allActionable.every((draft) => isDraftReady(draft, people))
  );
  const singleImportedPerson = $derived(
    importedPeople.length === 1 ? people.find((person) => person.id === importedPeople[0]) : undefined
  );

  $effect(() => {
    onBusyChange?.(panelBusy);
  });

  onMount(() => {
    const abortPanel = () => panelScope.abort();
    if (signal.aborted) {
      panelScope.abort();
      return () => onBusyChange?.(false);
    }
    signal.addEventListener("abort", abortPanel, { once: true });
    selectionVersion = version;
    void openFolder([], false);
    return () => {
      signal.removeEventListener("abort", abortPanel);
      panelScope.abort();
      onBusyChange?.(false);
    };
  });

  async function openFolder(next: BrowseEntry[], focus = true) {
    browsing = true;
    browseError = false;
    scanError = "";
    attemptedBrowse = next;
    try {
      listing = await browse(next.at(-1), requestSignal);
      if (requestSignal.aborted) return;
      trail = next;
      if (focus) {
        await tick();
        if (!requestSignal.aborted) heading?.focus();
      }
    } catch {
      if (!requestSignal.aborted) browseError = true;
    } finally {
      browsing = false;
    }
  }

  async function runScan(target: BrowseEntry) {
    scanning = true;
    scanError = "";
    scanTarget = target;
    requiresReview = "";
    refreshFailed = false;
    importedCount = 0;
    importedPeople = [];
    // The scan's ownership metadata only matches the library version from
    // before the request; a refresh that lands meanwhile must not vouch for it.
    const scanVersion = version;
    try {
      const result = await scanFolderTree({ root: target.root, path: target.path }, requestSignal);
      if (requestSignal.aborted) return;
      selectionVersion = scanVersion;
      scanResult = result;
      drafts = buildProposalDrafts(result, people);
      if (version !== scanVersion) requiresReview = message("next.library.scan.changedWhileScanning");
      await tick();
      if (!requestSignal.aborted) proposalsHeading?.focus();
    } catch (reason) {
      if (requestSignal.aborted) return;
      const code = reason instanceof LibraryError ? reason.code : undefined;
      scanError =
        code === "library_read_only"
          ? message("next.library.scan.readOnly")
          : code === "path_not_allowed"
            ? message("next.library.scan.outsideScope")
            : message("next.library.scan.failed");
    } finally {
      scanning = false;
    }
  }

  function dismissProposal(draft: ProposalDraft) {
    draft.dismissed = true;
    draft.selected = false;
  }

  function dismissSelected() {
    for (const draft of selectedActionable) dismissProposal(draft);
  }

  function restoreDismissed() {
    for (const draft of drafts) {
      if (draft.dismissed) {
        draft.dismissed = false;
        draft.selected = pendingProposalFiles(draft).length > 0;
      }
    }
  }

  function resetToChooser() {
    scanResult = undefined;
    drafts = [];
    scanError = "";
    requiresReview = "";
    refreshFailed = false;
    importedCount = 0;
    importedPeople = [];
    void tick().then(() => {
      if (!requestSignal.aborted) heading?.focus();
    });
  }

  async function refreshReview() {
    refreshing = true;
    refreshFailed = false;
    try {
      const freshScan = scanTarget
        ? await scanFolderTree({ root: scanTarget.root, path: scanTarget.path }, requestSignal)
        : undefined;
      if (requestSignal.aborted) return;
      const updated = await refresh();
      if (requestSignal.aborted) return;
      if (!updated?.version) {
        refreshFailed = true;
        return;
      }
      selectionVersion = updated.version;
      const baseResult = freshScan ?? scanResult;
      if (baseResult) {
        const reconciled = reconcileScanResult(baseResult, updated);
        scanResult = reconciled;
        drafts = mergeProposalDrafts(drafts, reconciled, updated.people);
      }
      requiresReview = "";
    } catch {
      if (!requestSignal.aborted) refreshFailed = true;
    } finally {
      refreshing = false;
    }
  }

  function recordFailure(draft: ProposalDraft, reason: unknown) {
    const code = reason instanceof LibraryError ? reason.code : undefined;
    if (code === "library_changed") {
      requiresReview = text.libraryChanged;
    } else if (reason instanceof LibraryError && reason.status < 500) {
      draft.error =
        code === "file_changed"
          ? text.addFileChanged
          : code === "path_not_allowed"
            ? text.addOutsideScope
            : code === "file_unlisted"
              ? text.addUnlisted
              : code === "library_read_only"
                ? text.addReadOnly
                : text.addFailed;
    } else {
      draft.uncertain = true;
      requiresReview = text.addReviewRequired;
    }
  }

  async function importBatch(batch: ProposalDraft[]) {
    if (!batch.length || busy || requiresReview) return;
    importing = true;
    requiresReview = "";
    refreshFailed = false;
    let activeVersion = selectionVersion || version;
    let lastReceiptVersion = "";
    let batchAdded = 0;
    try {
      outer: for (const draft of batch) {
        draft.error = undefined;
        const files = pendingProposalFiles(draft);
        for (const [index, file] of files.entries()) {
          const destination = draft.personId ? { person_id: draft.personId } : { name: draft.name.trim() };
          try {
            const receipt = await register(file, destination, activeVersion, requestSignal);
            if (requestSignal.aborted) return;
            applyImportReceipt(drafts, draft, file, receipt);
            batchAdded += 1;
            importedCount += 1;
            if (!importedPeople.includes(receipt.person_id)) importedPeople = [...importedPeople, receipt.person_id];
            if (receipt.version) {
              activeVersion = receipt.version;
              lastReceiptVersion = receipt.version;
              selectionVersion = receipt.version;
            } else if (index + 1 < files.length) {
              requiresReview = text.addReviewRequired;
              break outer;
            }
          } catch (reason) {
            if (!requestSignal.aborted) recordFailure(draft, reason);
            break outer;
          }
        }
      }
      if (!requestSignal.aborted && batchAdded > 0) {
        refreshing = true;
        try {
          const updated = await refresh();
          if (requestSignal.aborted) return;
          if (!updated?.version) {
            refreshFailed = true;
          } else {
            if (scanResult) {
              const reconciled = reconcileScanResult(scanResult, updated);
              scanResult = reconciled;
              drafts = mergeProposalDrafts(drafts, reconciled, updated.people, { preserveStatus: true });
            }
            if (lastReceiptVersion && updated.version === lastReceiptVersion) {
              selectionVersion = updated.version;
            } else if (!requiresReview && drafts.some((draft) => pendingProposalFiles(draft).length > 0)) {
              requiresReview = text.libraryChanged;
            }
          }
        } finally {
          refreshing = false;
        }
      }
    } finally {
      importing = false;
    }
  }
</script>

{#if !scanResult}
  <section class="pane scan-chooser" aria-labelledby="scan-choose-heading" aria-busy={browsing || scanning}>
    <div class="scan-header">
      <div>
        <h2 id="scan-choose-heading" tabindex="-1" bind:this={heading}>
          {trail.at(-1)?.name ?? message("next.library.scan.chooseHeading")}
        </h2>
        <p class="scan-subtitle">{message("next.library.scan.chooseHelp")}</p>
      </div>
      <button type="button" class="ui-button" data-kind="quiet" data-size="small" disabled={busy} onclick={close}>
        {text.cancel}
      </button>
    </div>

    {#if trail.length}
      <div class="scan-nav">
        <button
          class="ui-button"
          data-kind="quiet"
          data-size="small"
          type="button"
          disabled={busy}
          onclick={() => openFolder(trail.slice(0, -1))}
        >
          <ChevronLeft size={16} aria-hidden="true" />{text.parentFolder}
        </button>
        <button
          class="ui-button"
          data-kind="primary"
          data-size="small"
          type="button"
          disabled={busy}
          onclick={() => {
            const current = trail.at(-1);
            if (current) void runScan(current);
          }}
        >
          <FolderSearch size={16} aria-hidden="true" />{message("next.library.scan.scanFolder")}
        </button>
      </div>
    {/if}

    {#if browsing}<p role="status">{text.browsing}</p>{/if}
    {#if scanning}<p role="status">{message("next.library.scan.scanning")}</p>{/if}
    {#if browseError}
      <p role="alert" class="library-edit-error">{text.browseFailed}</p>
      <button class="ui-button" data-size="small" type="button" onclick={() => openFolder(attemptedBrowse)}>
        {text.retry}
      </button>
    {/if}
    {#if scanError}
      <p role="alert" class="library-edit-error">{scanError}</p>
      {#if scanTarget}
        <button class="ui-button" data-size="small" type="button" onclick={() => scanTarget && runScan(scanTarget)}>
          {text.retry}
        </button>
      {/if}
    {/if}

    {#if directories.length}
      <ul class="scan-entries">
        {#each directories as entry (`${entry.root}/${entry.path}`)}
          <li>
            <button type="button" class="folder-open" disabled={busy} onclick={() => openFolder([...trail, entry])}>
              <Folder size={16} aria-hidden="true" /><span>{entry.name}</span>
            </button>
            <button type="button" class="ui-button" data-size="small" disabled={busy} onclick={() => runScan(entry)}>
              <FolderSearch size={16} aria-hidden="true" />{message("next.library.scan.scanRoot")}
            </button>
          </li>
        {/each}
      </ul>
    {:else if !browsing && !browseError}
      <p>{trail.length ? text.noBrowseEntries : text.noBrowseRoots}</p>
    {/if}
    {#if listing?.truncated}<p role="status">{text.browseTruncated}</p>{/if}
  </section>
{:else}
  <section class="scan-proposals" aria-labelledby="scan-proposals-heading" aria-busy={importing || refreshing}>
    <div class="scan-header">
      <div>
        <h2 id="scan-proposals-heading" tabindex="-1" bind:this={proposalsHeading}>
          {message("next.library.scan.proposalsHeading", { folder: scanResult.folder_name })}
        </h2>
        <p class="scan-subtitle">
          {message("next.library.scan.proposalsSummary", {
            proposals: plural(
              { one: "next.library.scan.proposalCount.one", other: "next.library.scan.proposalCount.other" },
              visible.length
            ),
            files: text.fileCount(scanResult.file_count),
          })}
        </p>
      </div>
      <div class="scan-header-actions">
        {#if dismissed.length}
          <button
            type="button"
            class="ui-button"
            data-kind="quiet"
            data-size="small"
            disabled={busy}
            onclick={restoreDismissed}
          >
            {plural(
              { one: "next.library.scan.restoreDismissed.one", other: "next.library.scan.restoreDismissed.other" },
              dismissed.length
            )}
          </button>
        {/if}
        <button
          type="button"
          class="ui-button"
          data-kind="quiet"
          data-size="small"
          disabled={busy}
          onclick={resetToChooser}
        >
          {message("next.library.scan.scanAnother")}
        </button>
      </div>
    </div>

    {#if scanResult.truncated}
      <aside class="notice scan-notice" role="status">
        <p>{message("next.library.scan.moreFiles")}</p>
      </aside>
    {/if}

    {#if !scanResult.proposals.length}
      <p role="status">{message("next.library.scan.noProposals")}</p>
    {:else if !visible.length}
      <p role="status">{message("next.library.scan.allDismissed")}</p>
    {:else}
      <ol class="sheet sheet-rows proposal-list">
        {#each visible as draft (proposalIdentity(draft.proposal))}
          <ScanProposalCard {draft} {people} {busy} dismiss={() => dismissProposal(draft)} />
        {/each}
      </ol>
    {/if}

    {#if requiresReview}<p role="alert" class="library-edit-error">{requiresReview}</p>{/if}
    {#if refreshFailed}<p role="alert" class="library-edit-error">{text.addRefreshFailed}</p>{/if}

    <div class="sticky-actions scan-footer">
      <div class="scan-footer-summary" role="status">
        {#if importing}
          <strong>{message("next.library.scan.importing")}</strong>
        {:else if importedCount > 0}
          <strong>
            {message("next.library.scan.importedSummary", {
              files: text.fileCount(importedCount),
              people: plural(
                { one: "next.library.scan.proposalCount.one", other: "next.library.scan.proposalCount.other" },
                importedPeople.length
              ),
            })}
          </strong>
        {:else if !allActionable.length && scanResult.proposals.length > 0}
          <span>{message("next.library.scan.noPendingFiles")}</span>
        {/if}
      </div>
      <div class="scan-footer-actions">
        {#if requiresReview || refreshFailed}
          <button type="button" class="ui-button" disabled={refreshing} onclick={refreshReview}>
            {text.refreshLibrary}
          </button>
        {/if}
        {#if selectedActionable.length > 0}
          <button type="button" class="ui-button" data-kind="quiet" disabled={busy} onclick={dismissSelected}>
            {message("next.library.scan.dismissSelected")}
          </button>
        {/if}
        {#if allActionable.length > 0}
          <button
            type="button"
            class="ui-button"
            data-kind={selectedActionable.length > 0 ? "primary" : undefined}
            disabled={!canImportSelected}
            onclick={() => importBatch(selectedActionable)}
          >
            <Plus size={16} aria-hidden="true" />{message("next.library.scan.addSelected", { count: selectedFiles })}
          </button>
          <button
            type="button"
            class="ui-button"
            data-kind={selectedActionable.length === 0 ? "primary" : undefined}
            disabled={!canImportAll}
            onclick={() => importBatch(allActionable)}
          >
            {message("next.library.scan.addAll", { count: allPendingFiles })}
          </button>
        {:else if importedCount > 0}
          {#if singleImportedPerson}
            <a class="ui-button" data-kind="primary" href={personHref(singleImportedPerson)}>
              {text.openNamedPerson(singleImportedPerson.name)}
            </a>
          {/if}
          <a class="ui-button" data-kind={singleImportedPerson ? "quiet" : "primary"} href="/next/">{text.done}</a>
        {/if}
      </div>
    </div>
  </section>
{/if}

<style>
  .scan-chooser,
  .scan-proposals {
    margin-block: var(--section-gap);
  }
  .scan-header,
  .scan-nav,
  .scan-header-actions,
  .scan-footer,
  .scan-footer-actions {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem 0.75rem;
  }
  .scan-header,
  .scan-footer {
    justify-content: space-between;
  }
  .scan-header h2 {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .scan-subtitle {
    color: var(--c-text-2);
    font-size: 0.875rem;
    margin: 0.2rem 0 0;
    overflow-wrap: anywhere;
  }
  .scan-nav {
    margin-block: 0.75rem 0.5rem;
  }
  .scan-entries {
    list-style: none;
    padding: 0;
    margin: 0.75rem 0 0;
    border-block: 1px solid var(--c-border);
    max-block-size: 44vh;
    overflow: auto;
  }
  .scan-entries li {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.25rem 0;
  }
  .scan-entries li + li {
    border-top: 1px solid var(--c-border);
  }
  .folder-open {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    flex: 1;
    min-inline-size: 0;
    border: 0;
    background: transparent;
    color: var(--c-text);
    text-align: start;
    padding: 0.5rem;
  }
  .folder-open:hover:not(:disabled) {
    background: var(--c-surface-2);
  }
  .scan-notice {
    margin-block: 0.75rem;
  }
  .scan-notice p {
    margin: 0;
  }
  .proposal-list {
    list-style: none;
    padding: 0;
    margin: var(--section-heading-gap) 0 0;
  }
  .scan-footer {
    margin-block-start: var(--section-gap);
  }
  .scan-footer-actions {
    margin-inline-start: auto;
  }
</style>
