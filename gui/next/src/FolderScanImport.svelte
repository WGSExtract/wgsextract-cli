<script lang="ts">
  import { importedFilesNotListed } from "./folder-scan-import.ts";
  import { folderDiagnosticError } from "./root-diagnostics.ts";
  import { pollWhileVisible } from "./poll-visible.ts";
  import { FolderSearch } from "@lucide/svelte";
  import { onDestroy } from "svelte";
  import {
    cancelFolderScan,
    deepScanStatus,
    importScannedPlan,
    LibraryError,
    scanFolder,
    startDeepScan,
    type DeepScan,
    type ImportItem,
    type ScanFile,
    type ScanLayoutMode,
    type ScanLimited,
    type ScanOriginMode,
    type ScanPlan,
    type ScanDecision,
    type ScanProposal,
  } from "./library-edit.ts";
  import type { Library, Person } from "./library.ts";
  import { bytes } from "./jobs/format.ts";
  import { formatNumber, message, plural } from "./locale.ts";
  import { routeHref } from "./router.ts";
  import { personHref } from "./routes/library/model.ts";
  import { pickFolder } from "./settings/api.ts";
  import { text } from "./strings.ts";

  let {
    people,
    initialPerson,
    version,
    signal,
    refresh,
  }: {
    people: Person[];
    initialPerson?: string;
    version: string;
    signal: AbortSignal;
    refresh: () => Promise<Library | undefined>;
  } = $props();

  type ScannedFolder = { path: string; layout: ScanLayoutMode; originMode: ScanOriginMode };

  let folderPath = $state("");
  let layout = $state<ScanLayoutMode>("auto");
  let originMode = $state<ScanOriginMode>("auto");
  let scanning = $state(false);
  let importing = $state(false);
  let error = $state("");
  let plan = $state<ScanPlan>();
  let imported = $state<ImportItem[]>();
  let omittedImportedFiles = $state<string[]>([]);
  let planVersion = $state("");
  let notice = $state("");
  // The running deep scan's progress, and what it scans. A failed progress
  // check stalls it: the scan may still run, so its ID (and with it Cancel)
  // stays until the scan is seen to end.
  let deep = $state<DeepScan["progress"]>();
  let deepId = $state("");
  let deepStalled = $state(false);
  let cancelling = $state(false);
  // The scan whose progress is being checked, and the one this panel asked
  // to cancel: a "done" from a check that crossed the cancel is ignored, as
  // the cancel discards that plan.
  let following = "";
  let stopDeepFollow: (() => void) | undefined;
  let cancelledId = "";
  let deepVersion = "";
  let quick: { plan: ScanPlan; version: string; id: string } | undefined;
  // The retained scan whose plan is currently shown.
  let planScanId = "";
  let scanned: ScannedFolder | undefined;
  // Ends this panel's requests when it closes, as well as with the page.
  const own = new AbortController();
  $effect(() => {
    const stop = () => own.abort();
    signal.addEventListener("abort", stop, { once: true });
    return () => signal.removeEventListener("abort", stop);
  });
  onDestroy(() => {
    own.abort();
    discardScans(deepId, planScanId, quick?.id);
  });
  const limitedKeys = {
    depth: "next.scan.limitedDepth",
    entries: "next.scan.limitedEntries",
    files: "next.scan.limitedFiles",
  } as const;

  const proposals = $derived(plan ? [...plan.entries, ...plan.singlets] : []);
  const selectedProposals = $derived(
    proposals.filter((item) => item.include && item.files.some((file) => file.include))
  );
  const selectedFileCount = $derived(
    selectedProposals.reduce((sum, item) => sum + item.files.filter((file) => file.include).length, 0)
  );
  const planStale = $derived(Boolean(plan) && planVersion !== version);
  const canImport = $derived(
    !scanning &&
      !importing &&
      !planStale &&
      selectedFileCount > 0 &&
      selectedProposals.every((item) => Boolean(item.merge_into_person_id || item.name.trim()))
  );

  function countOrigins(files: ScanFile[]) {
    let lab = 0;
    let generated = 0;
    for (const file of files) {
      if (!file.include) continue;
      if (file.origin === "generated") generated += 1;
      else lab += 1;
    }
    return { lab, generated };
  }

  async function chooseNativeFolder() {
    error = "";
    try {
      const chosen = await pickFolder(message("next.scan.chooseFolder"), folderPath || undefined);
      if (chosen) {
        folderPath = chosen;
        await runScan();
      }
    } catch {
      error = message("next.scan.failed");
    }
  }

  // A plan keeps the library version from before its scan, so an import
  // after the library changed mid-scan is refused as stale.
  function showPlan(result: ScanPlan, versionAtStart: string, scanId: string) {
    const all = [...result.entries, ...result.singlets];
    for (const item of all) {
      item.merge_into_person_id = item.existing_person_id ?? (all.length === 1 ? (initialPerson ?? "") : "");
    }
    plan = result;
    planVersion = versionAtStart;
    planScanId = scanId;
  }

  function discardScans(...ids: (string | undefined)[]) {
    for (const id of new Set(ids)) if (id) void cancelFolderScan(id).catch(() => undefined);
  }

  function releasePlans() {
    discardScans(planScanId, quick?.id);
    planScanId = "";
    quick = undefined;
  }

  function limitedMessage(limited: ScanLimited) {
    return message(limitedKeys[limited.reason], { limit: formatNumber(limited.limit) });
  }

  async function runScan(event?: SubmitEvent) {
    event?.preventDefault();
    const target = folderPath.trim();
    if (!target || scanning || importing) return;
    await quickScan({ path: target, layout, originMode }, version);
  }

  async function quickScan(folder: ScannedFolder, versionAtStart: string) {
    scanning = true;
    error = "";
    notice = "";
    imported = undefined;
    omittedImportedFiles = [];
    releasePlans();
    try {
      const { scan_id, ...result } = await scanFolder(folder.path, folder.layout, folder.originMode, own.signal);
      if (own.signal.aborted) {
        discardScans(scan_id);
        return;
      }
      scanned = folder;
      showPlan(result, versionAtStart, scan_id);
      if (plan) quick = { plan, version: versionAtStart, id: scan_id };
    } catch (cause) {
      if (own.signal.aborted) return;
      plan = undefined;
      error =
        folderDiagnosticError(cause, folder.path) ??
        (cause instanceof LibraryError && cause.code === "path_not_allowed"
          ? text.addOutsideScope
          : message("next.scan.failed"));
    } finally {
      scanning = false;
    }
  }

  async function scanDeeper(versionAtStart: string) {
    if (!scanned || !quick || scanning || importing) return;
    scanning = true;
    error = "";
    notice = "";
    deep = { folders: 0, entries: 0, files: 0 };
    let view: DeepScan;
    try {
      view = await startDeepScan(scanned.path, scanned.layout, scanned.originMode);
    } catch {
      if (!own.signal.aborted) endDeep("failed");
      return;
    }
    if (own.signal.aborted) {
      discardScans(view.scan_id);
      return;
    }
    deepId = view.scan_id;
    cancelledId = "";
    deepVersion = versionAtStart;
    plan = undefined;
    planScanId = "";
    await followDeep(view);
  }

  // Follows the deep scan until it ends, from `first` or a fresh check.
  async function followDeep(first?: DeepScan) {
    const id = deepId;
    following = id;
    deepStalled = false;
    error = "";
    let view: DeepScan | undefined;
    try {
      own.signal.throwIfAborted();
      const signal = own.signal;
      if (first?.state === "running") deep = first.progress;
      view = await new Promise<DeepScan | undefined>((resolve, reject) => {
        const onAbort = () =>
          reject(signal.reason instanceof Error ? signal.reason : new DOMException("Aborted", "AbortError"));
        signal.addEventListener("abort", onAbort, { once: true });
        let reading = false;
        const stop = pollWhileVisible(
          async (pollSignal) => {
            try {
              if (deepId !== id) {
                signal.removeEventListener("abort", onAbort);
                resolve(undefined);
                return null;
              }
              reading = true;
              const next = first ?? (await deepScanStatus(id, pollSignal));
              first = undefined;
              signal.throwIfAborted();
              if (deepId !== id) {
                signal.removeEventListener("abort", onAbort);
                resolve(undefined);
                return null;
              }
              if (next.state === "running") {
                deep = next.progress;
                return 500;
              }
              signal.removeEventListener("abort", onAbort);
              resolve(next);
            } catch (error) {
              signal.removeEventListener("abort", onAbort);
              reject(error instanceof Error ? error : new Error(String(error)));
            } finally {
              reading = false;
            }
            return null;
          },
          500,
          { signal }
        );
        stopDeepFollow = () => {
          // Let a status reply crossing Cancel finish; never apply its discarded plan.
          if (reading) return;
          stop();
          signal.removeEventListener("abort", onAbort);
          resolve(undefined);
        };
      });
    } catch (cause) {
      if (own.signal.aborted || deepId !== id) return;
      if (cause instanceof LibraryError && cause.status === 404) {
        endDeep("failed");
      } else {
        deepStalled = true;
        error = message("next.scan.deepStalled");
      }
      return;
    } finally {
      if (following === id) {
        following = "";
        stopDeepFollow = undefined;
      }
    }
    // A scan being cancelled is ended by its cancel.
    if (!view || own.signal.aborted || deepId !== id || (view.state === "done" && cancelledId === id)) return;
    endDeep(view.state, view.plan);
  }

  function endDeep(state: DeepScan["state"], result?: ScanPlan) {
    const id = deepId;
    deepId = "";
    stopDeepFollow?.();
    deep = undefined;
    deepStalled = false;
    scanning = false;
    error = "";
    if (state === "done" && result) {
      showPlan(result, deepVersion, id);
      return;
    }
    if (quick) {
      plan = quick.plan;
      planVersion = quick.version;
      planScanId = quick.id;
    }
    if (state === "cancelled") notice = message("next.scan.deepCancelled");
    else error = message("next.scan.failed");
  }

  async function cancelDeep() {
    const id = deepId;
    if (!id || cancelling) return;
    cancelling = true;
    cancelledId = id;
    let view: DeepScan | undefined;
    try {
      view = await cancelFolderScan(id);
    } catch {
      cancelledId = "";
      if (!own.signal.aborted && deepId === id) {
        error = message("next.scan.cancelFailed");
        // A crossed "done" may already have stopped the progress check.
        if (following !== id) deepStalled = true;
      }
      return;
    } finally {
      cancelling = false;
    }
    if (deepId !== id) return;
    // Cancelled (or gone), the quick results come back; one still stopping
    // is seen to end, by a fresh check if it stalled.
    if (view?.state !== "running") endDeep(view?.state === "failed" ? "failed" : "cancelled");
    else if (following !== id) await followDeep();
  }

  function toggleFileOrigin(file: ScanFile) {
    file.origin = file.origin === "generated" ? "lab" : "generated";
  }

  function moveFileBetweenProposals(source: ScanProposal, file: ScanFile, targetKey: string) {
    if (!plan || !targetKey || source.key === targetKey) return;
    const target = proposals.find((item) => item.key === targetKey);
    if (!target) return;
    source.files = source.files.filter((entry) => entry.path !== file.path);
    target.files = [...target.files, file];
  }

  // An import sends only what the user decided: each proposal's
  // person and the IDs of its ticked files by origin.
  function decisions(selected: ScanProposal[]): ScanDecision[] {
    return selected.map((item) => {
      const ticked = item.files.filter((file) => file.include);
      return {
        key: item.key,
        lab: ticked.filter((file) => file.origin !== "generated").map((file) => file.id),
        generated: ticked.filter((file) => file.origin === "generated").map((file) => file.id),
        ...(item.merge_into_person_id ? { person_id: item.merge_into_person_id } : { name: item.name.trim() }),
      };
    });
  }

  // An import refused because the library changed, or because the server
  // no longer has an importable plan, needs a new scan.
  function stalePlan(reason: unknown): reason is LibraryError {
    return (
      reason instanceof LibraryError &&
      (reason.code === "library_changed" || reason.code === "not_found" || reason.code === "conflict")
    );
  }

  async function refreshSavedImport() {
    importing = true;
    try {
      const library = await refresh();
      if (own.signal.aborted) return;
      if (!library?.version) {
        notice = text.librarySavedRefreshRequired;
        return;
      }
      omittedImportedFiles = importedFilesNotListed(imported ?? [], library);
      notice = "";
    } catch {
      if (!own.signal.aborted) notice = text.librarySavedRefreshRequired;
    } finally {
      importing = false;
    }
  }

  async function submitImport() {
    if (!plan || !planScanId || !canImport) return;
    const scanId = planScanId;
    importing = true;
    error = "";
    notice = "";
    try {
      const result = await importScannedPlan(scanId, decisions(selectedProposals), planVersion, own.signal);
      if (own.signal.aborted) return;
      planScanId = "";
      if (quick?.id !== scanId) discardScans(quick?.id);
      quick = undefined;
      imported = result.imported;
      if (result.refresh_required) {
        notice = text.librarySavedRefreshRequired;
        return;
      }
      const library = await refresh();
      if (own.signal.aborted) return;
      if (!library?.version) {
        notice = text.librarySavedRefreshRequired;
        return;
      }
      omittedImportedFiles = importedFilesNotListed(result.imported, library);
    } catch (reason) {
      if (own.signal.aborted) return;
      if (imported) notice = text.librarySavedRefreshRequired;
      else if (stalePlan(reason)) await replan(reason.code);
      else error = message("next.scan.importFailed");
    } finally {
      importing = false;
    }
  }

  // Scan again at the same depth so the user can review new proposals.
  async function replan(reason: LibraryError["code"]) {
    const libraryChanged = reason === "library_changed";
    const depth = plan?.depth;
    importing = true;
    plan = undefined;
    releasePlans();
    const next = await refresh();
    importing = false;
    if (own.signal.aborted) return;
    if (!scanned) {
      error = libraryChanged ? text.libraryChanged : message("next.scan.importFailed");
      return;
    }
    await quickScan(scanned, next?.version ?? version);
    if (depth === "deep" && !own.signal.aborted && quick) await scanDeeper(version);
    if (plan && !error && !notice) {
      notice = message(libraryChanged ? "next.scan.rescanned" : "next.scan.rescannedExpired");
    }
  }
</script>

<section class="sheet sheet-pad folder-scan" aria-labelledby="scan-folder-heading">
  <div class="scan-head">
    <FolderSearch size={18} aria-hidden="true" />
    <div>
      <h2 id="scan-folder-heading">{message("next.scan.heading")}</h2>
      <p>{message("next.scan.help")}</p>
    </div>
  </div>

  <form class="scan-controls" onsubmit={runScan} aria-busy={scanning || importing}>
    <div class="scan-path-row">
      <label class="scan-field scan-path-field">
        <span>{message("next.scan.folderLabel")}</span>
        <input
          type="text"
          bind:value={folderPath}
          placeholder={message("next.scan.folderPlaceholder")}
          disabled={scanning || importing}
        />
      </label>
      <button
        class="ui-button"
        data-size="small"
        type="button"
        disabled={scanning || importing}
        onclick={chooseNativeFolder}
      >
        {message("next.scan.chooseFolder")}
      </button>
    </div>

    <div class="scan-qualifiers">
      <label class="scan-field">
        <span>{message("next.scan.layoutLabel")}</span>
        <select bind:value={layout} disabled={scanning || importing}>
          <option value="auto">{message("next.scan.layoutAuto")}</option>
          <option value="single-tester">{message("next.scan.layoutSingle")}</option>
          <option value="subfolders-per-tester">{message("next.scan.layoutSubfolders")}</option>
          <option value="multi-tester">{message("next.scan.layoutMulti")}</option>
        </select>
      </label>
      <label class="scan-field">
        <span>{message("next.scan.originLabel")}</span>
        <select bind:value={originMode} disabled={scanning || importing}>
          <option value="auto">{message("next.scan.originAuto")}</option>
          <option value="top-lab-subfolders-generated">{message("next.scan.originTopLab")}</option>
          <option value="mixed">{message("next.scan.originMixed")}</option>
        </select>
      </label>
      <button
        class="ui-button"
        data-kind="primary"
        data-size="small"
        type="submit"
        disabled={!folderPath.trim() || scanning || importing}
      >
        {scanning ? message("next.scan.scanning") : message("next.scan.scanButton")}
      </button>
    </div>
  </form>

  {#if error}<p class="scan-error" role="alert">{error}</p>{/if}
  {#if notice}<p role="status">{notice}</p>{/if}
  {#if deep}
    <div class="scan-deep" role="status">
      <span>
        {message("next.scan.deepProgress", { folders: formatNumber(deep.folders), files: formatNumber(deep.files) })}
      </span>
      {#if deepStalled}
        <button class="ui-button" data-size="small" type="button" onclick={() => void followDeep()}>
          {message("next.scan.checkAgain")}
        </button>
      {/if}
      <button
        class="ui-button"
        data-size="small"
        type="button"
        disabled={!deepId || cancelling}
        onclick={() => void cancelDeep()}
      >
        {message("next.scan.cancelDeep")}
      </button>
    </div>
  {/if}

  {#if imported}
    {@const total = imported.reduce((sum, item) => sum + item.added.length, 0)}
    <div class="scan-done" role="status">
      <strong>{message("next.scan.imported", { count: String(total) })}</strong>
      {#if omittedImportedFiles.length}
        <div class="scan-omitted-files">
          <p>
            {plural(
              { one: "next.scan.addedNotListed.one", other: "next.scan.addedNotListed.other" },
              omittedImportedFiles.length
            )}
          </p>
          <ul>
            {#each omittedImportedFiles as path (path)}<li><code>{path}</code></li>{/each}
          </ul>
          <p>
            {plural(
              { one: "next.scan.addedSafe.one", other: "next.scan.addedSafe.other" },
              omittedImportedFiles.length
            )}
          </p>
        </div>
      {/if}
      <div class="scan-done-links">
        {#if notice}
          <button type="button" class="ui-button" disabled={importing} onclick={() => void refreshSavedImport()}>
            {text.refreshLibrary}
          </button>
        {/if}
        <a class="ui-button" data-kind="primary" data-size="small" href={routeHref("")}>{text.allPeople}</a>
        {#if people.length === 1 && people[0]}
          <a class="ui-button" data-size="small" href={personHref(people[0])}>{people[0].name}</a>
        {/if}
      </div>
    </div>
  {:else if plan}
    {#if planStale}
      <div class="scan-deep" role="status">
        <span>{message("next.scan.stale")}</span>
        <button
          class="ui-button"
          data-size="small"
          type="button"
          disabled={scanning || importing}
          onclick={() => {
            if (planStale && !scanning && !importing) void replan("library_changed");
          }}
        >
          {text.refreshLibrary}
        </button>
      </div>
    {/if}
    {#if plan.limited}
      <div class="scan-deep" role="status">
        <span>{limitedMessage(plan.limited)}</span>
        {#if plan.depth === "quick"}
          <button
            class="ui-button"
            data-size="small"
            type="button"
            disabled={scanning || importing}
            onclick={() => void scanDeeper(version)}
          >
            {message("next.scan.scanDeeper")}
          </button>
        {/if}
      </div>
    {/if}
    {#if plan.skipped_links}
      <p role="status">{message("next.scan.skippedLinks", { count: formatNumber(plan.skipped_links) })}</p>
    {/if}
    {#if !proposals.length}
      <p role="status">{message("next.scan.empty")}</p>
    {:else}
      <ol class="scan-proposals">
        {#each proposals as proposal (proposal.key)}
          {@const counts = countOrigins(proposal.files)}
          <li class="scan-proposal">
            <div class="proposal-header">
              <label class="proposal-toggle">
                <input type="checkbox" bind:checked={proposal.include} disabled={importing} />
                <strong>{proposal.name || proposal.sample_id || proposal.folder}</strong>
              </label>
              <span class="proposal-meta">
                {bytes(proposal.files.reduce((sum, file) => sum + (file.include ? file.size : 0), 0))}
              </span>
            </div>

            {#if proposal.include}
              <div class="proposal-target">
                <label class="scan-field">
                  <span>{message("next.scan.addToExisting")}</span>
                  <select bind:value={proposal.merge_into_person_id} disabled={importing}>
                    <option value="">{message("next.scan.createNew")}</option>
                    {#each people as person (person.id)}
                      <option value={person.id}>{person.name}</option>
                    {/each}
                  </select>
                </label>
                {#if !proposal.merge_into_person_id}
                  <label class="scan-field">
                    <span>{message("next.scan.personName")}</span>
                    <input type="text" bind:value={proposal.name} maxlength="120" disabled={importing} />
                  </label>
                {/if}
              </div>

              <details class="proposal-files">
                <summary>
                  {message("next.scan.reviewFiles", {
                    count: String(counts.lab + counts.generated),
                    lab: String(counts.lab),
                    generated: String(counts.generated),
                  })}
                </summary>
                <ul class="proposal-file-list">
                  {#each proposal.files as file (file.path)}
                    <li>
                      <input type="checkbox" bind:checked={file.include} disabled={importing || file.online_only} />
                      <span class="tag">{file.role === "microarray" ? "MICROARRAY" : file.role.toUpperCase()}</span>
                      {#if file.online_only}<span class="tag">{message("next.shell.onlineOnly")}</span>{/if}
                      <span class="scan-file-name">
                        <bdi>{file.name}</bdi>
                        {#if file.folder}<small><bdi>{file.folder}</bdi></small>{/if}
                      </span>
                      <button
                        type="button"
                        class="origin-pill"
                        class:is-lab={file.origin === "lab"}
                        disabled={importing}
                        onclick={() => toggleFileOrigin(file)}
                      >
                        {file.origin === "generated"
                          ? message("next.files.generated")
                          : message("next.files.labOriginal")}
                      </button>
                      {#if proposals.length > 1}
                        <select
                          aria-label={message("next.scan.moveToGroup")}
                          disabled={importing}
                          value={proposal.key}
                          onchange={(event) => moveFileBetweenProposals(proposal, file, event.currentTarget.value)}
                        >
                          {#each proposals as other (other.key)}
                            <option value={other.key}>{other.name || other.key}</option>
                          {/each}
                        </select>
                      {/if}
                    </li>
                  {/each}
                </ul>
              </details>
            {/if}
          </li>
        {/each}
      </ol>

      <div class="scan-submit">
        <button class="ui-button" data-kind="primary" type="button" disabled={!canImport} onclick={submitImport}>
          {importing
            ? message("next.scan.importing")
            : message("next.scan.importSelected", { count: String(selectedFileCount) })}
        </button>
      </div>
    {/if}
  {/if}
</section>

<style>
  .scan-omitted-files {
    flex-basis: 100%;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  /* A large import can leave thousands of files unlisted. */
  .scan-omitted-files ul {
    max-block-size: 12rem;
    overflow-y: auto;
  }
  .folder-scan {
    display: grid;
    gap: 0.9rem;
    margin-block-end: 1rem;
  }
  .scan-head {
    display: flex;
    gap: 0.65rem;
    align-items: flex-start;
  }
  .scan-head h2 {
    margin: 0;
    font-size: 1rem;
  }
  .scan-head p {
    margin: 0.2rem 0 0;
    color: var(--c-text-2);
    font-size: var(--fs-sm, 13px);
  }
  .scan-controls {
    display: grid;
    gap: 0.75rem;
  }
  .scan-path-row,
  .scan-qualifiers,
  .proposal-target {
    display: flex;
    flex-wrap: wrap;
    gap: 0.65rem;
    align-items: flex-end;
  }
  .scan-field {
    min-inline-size: 0;
    display: grid;
    gap: 0.25rem;
    flex: 1 1 13rem;
    font-size: var(--fs-sm, 13px);
  }
  .scan-path-field {
    flex: 1 1 20rem;
  }
  .scan-field input,
  .scan-field select {
    min-inline-size: 0;
    padding: 0.45rem 0.55rem;
    border-radius: var(--r-sm, 6px);
    border: 1px solid var(--c-border);
    background: var(--c-surface);
    color: var(--c-text);
  }
  .scan-error {
    color: var(--c-danger);
    margin: 0;
  }
  .scan-deep {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.65rem;
  }
  .scan-done {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
  }
  .scan-done-links {
    display: flex;
    gap: 0.5rem;
  }
  .scan-proposals {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    border-bottom: 1px solid var(--c-border);
  }
  .scan-proposal {
    border-top: 1px solid var(--c-border);
    padding: 0.75rem 0;
    display: grid;
    gap: 0.65rem;
  }
  .proposal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 0.5rem;
  }
  .proposal-toggle {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }
  .proposal-meta {
    color: var(--c-text-2);
    font-size: var(--fs-sm, 13px);
  }
  .proposal-files summary {
    cursor: pointer;
    font-size: var(--fs-sm, 13px);
    color: var(--c-text-2);
  }
  .proposal-file-list {
    list-style: none;
    margin: 0.5rem 0 0;
    padding: 0;
    max-block-size: 16rem;
    overflow: auto;
    border-top: 1px solid var(--c-border);
  }
  .proposal-file-list li {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.35rem 0;
    border-bottom: 1px solid var(--c-border);
    font-size: var(--fs-sm, 13px);
  }
  .scan-file-name {
    flex: 1 1 auto;
    min-inline-size: 0;
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    overflow-wrap: anywhere;
  }
  .scan-file-name small {
    color: var(--c-text-2);
  }
  .origin-pill {
    border: 1px solid var(--c-border);
    border-radius: 999px;
    padding: 0.15rem 0.55rem;
    font-size: 0.75rem;
    background: var(--c-surface-2);
    color: var(--c-text-2);
    cursor: pointer;
    white-space: nowrap;
  }
  .origin-pill.is-lab {
    border-color: var(--c-ok, #2d8a56);
    color: var(--c-ok, #2d8a56);
  }
  .scan-submit {
    display: flex;
    justify-content: flex-end;
  }
</style>
