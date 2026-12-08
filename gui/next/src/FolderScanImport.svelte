<script lang="ts">
  import { FolderSearch } from "@lucide/svelte";
  import { onDestroy } from "svelte";
  import {
    cancelDeepScan,
    deepScanStatus,
    importFolderPlan,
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
    type ScanProposal,
  } from "./library-edit.ts";
  import type { Library, Person } from "./library.ts";
  import { bytes } from "./jobs/format.ts";
  import { formatNumber, message } from "./locale.ts";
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

  let folderPath = $state("");
  let layout = $state<ScanLayoutMode>("auto");
  let originMode = $state<ScanOriginMode>("auto");
  let scanning = $state(false);
  let importing = $state(false);
  let error = $state("");
  let plan = $state<ScanPlan>();
  let imported = $state<ImportItem[]>();
  let currentVersion = $state("");
  let notice = $state("");
  // The running deep scan's progress, and what it scans.
  let deep = $state<DeepScan["progress"]>();
  let deepId = $state("");
  let scanned: { path: string; layout: ScanLayoutMode; originMode: ScanOriginMode } | undefined;
  // Ends this panel's requests when it closes, as well as with the page.
  const own = new AbortController();
  $effect(() => {
    const stop = () => own.abort();
    signal.addEventListener("abort", stop, { once: true });
    return () => signal.removeEventListener("abort", stop);
  });
  onDestroy(() => {
    own.abort();
    if (deepId) void cancelDeepScan(deepId);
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
  const canImport = $derived(
    !scanning &&
      !importing &&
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
  function showPlan(result: ScanPlan, planVersion: string) {
    const all = [...result.entries, ...result.singlets];
    for (const item of all) {
      item.merge_into_person_id = item.existing_person_id ?? (all.length === 1 ? (initialPerson ?? "") : "");
    }
    plan = result;
    currentVersion = planVersion;
  }

  function limitedMessage(limited: ScanLimited) {
    return message(limitedKeys[limited.reason], { limit: formatNumber(limited.limit) });
  }

  async function runScan(event?: SubmitEvent) {
    event?.preventDefault();
    const target = folderPath.trim();
    if (!target || scanning || importing) return;
    scanning = true;
    error = "";
    notice = "";
    imported = undefined;
    const planVersion = version;
    try {
      const result = await scanFolder(target, layout, originMode, own.signal);
      if (own.signal.aborted) return;
      scanned = { path: target, layout, originMode };
      showPlan(result, planVersion);
    } catch (cause) {
      if (own.signal.aborted) return;
      plan = undefined;
      error =
        cause instanceof LibraryError && cause.code === "path_not_allowed"
          ? text.addOutsideScope
          : message("next.scan.failed");
    } finally {
      scanning = false;
    }
  }

  async function scanDeeper() {
    if (!scanned || scanning || importing) return;
    const quick = plan;
    scanning = true;
    error = "";
    notice = "";
    deep = { folders: 0, entries: 0, files: 0 };
    const planVersion = version;
    try {
      let view = await startDeepScan(scanned.path, scanned.layout, scanned.originMode, own.signal);
      deepId = view.scan_id;
      plan = undefined;
      while (view.state === "running") {
        deep = view.progress;
        await new Promise((resolve) => setTimeout(resolve, 500));
        if (own.signal.aborted) return;
        view = await deepScanStatus(deepId, own.signal);
      }
      if (view.state === "done" && view.plan) {
        showPlan(view.plan, planVersion);
      } else {
        plan = quick;
        if (view.state === "cancelled") notice = message("next.scan.deepCancelled");
        else error = message("next.scan.failed");
      }
    } catch {
      if (own.signal.aborted) return;
      plan = quick;
      error = message("next.scan.failed");
    } finally {
      deepId = "";
      deep = undefined;
      scanning = false;
    }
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

  async function submitImport() {
    if (!plan || !canImport) return;
    importing = true;
    error = "";
    try {
      const activeVersion = currentVersion || version;
      const result = await importFolderPlan(plan, activeVersion, own.signal);
      if (own.signal.aborted) return;
      imported = result.imported;
      currentVersion = result.version;
      await refresh();
    } catch (reason) {
      if (own.signal.aborted) return;
      if (reason instanceof LibraryError && reason.code === "library_changed") {
        const next = await refresh();
        if (next?.version) currentVersion = next.version;
        error = text.libraryChanged;
      } else {
        error = message("next.scan.importFailed");
      }
    } finally {
      importing = false;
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
      <button
        class="ui-button"
        data-size="small"
        type="button"
        disabled={!deepId}
        onclick={() => void cancelDeepScan(deepId)}
      >
        {message("next.scan.cancelDeep")}
      </button>
    </div>
  {/if}

  {#if imported}
    {@const total = imported.reduce((sum, item) => sum + item.added.length, 0)}
    <div class="scan-done" role="status">
      <strong>{message("next.scan.imported", { count: String(total) })}</strong>
      <div class="scan-done-links">
        <a class="ui-button" data-kind="primary" data-size="small" href={routeHref("")}>{text.allPeople}</a>
        {#if people.length === 1}
          <a class="ui-button" data-size="small" href={personHref(people[0])}>{people[0].name}</a>
        {/if}
      </div>
    </div>
  {:else if plan}
    {#if plan.limited}
      <div class="scan-deep" role="status">
        <span>{limitedMessage(plan.limited)}</span>
        {#if plan.depth === "quick"}
          <button
            class="ui-button"
            data-size="small"
            type="button"
            disabled={scanning || importing}
            onclick={scanDeeper}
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
    gap: 0.75rem;
  }
  .scan-proposal {
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm, 8px);
    padding: 0.75rem;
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
