<script lang="ts">
  import { setFilesOrigin, type FileOrigin } from "../../library-edit.ts";
  import type { GenomeFile } from "../../library.ts";
  import BatchUnlistDialog from "./BatchUnlistDialog.svelte";
  import { metaText, removeOutputsErrorMessage, type LibraryManage } from "./metadata-text.ts";

  let {
    files,
    selectedIds,
    manage,
    onToggleAll,
    onClear,
  }: {
    files: GenomeFile[];
    selectedIds: ReadonlySet<string>;
    manage: LibraryManage;
    onToggleAll: () => void;
    onClear: () => void;
  } = $props();

  let busy = $state(false);
  let error = $state("");
  let confirmingUnlist = $state(false);
  let selectAllBox = $state<HTMLInputElement>();

  const selectedFiles = $derived(files.filter((file) => selectedIds.has(file.id)));
  const allSelected = $derived(files.length > 0 && selectedFiles.length === files.length);
  const someSelected = $derived(selectedFiles.length > 0 && selectedFiles.length < files.length);

  $effect(() => {
    if (selectAllBox) selectAllBox.indeterminate = someSelected;
  });

  async function applyOrigin(origin: FileOrigin) {
    const ids = selectedFiles.map((file) => file.id);
    if (!ids.length || busy) return;
    busy = true;
    error = "";
    try {
      await setFilesOrigin(ids, origin, manage.version, AbortSignal.timeout(15_000));
      onClear();
      await manage.edited(metaText.originSavedMany(origin, ids.length));
    } catch (reason) {
      const mapped = removeOutputsErrorMessage(reason);
      error = mapped.message;
      if (mapped.stale) manage.reload();
    } finally {
      busy = false;
    }
  }
</script>

<div class="person-files-toolbar">
  <label class="select-all-label">
    <input
      type="checkbox"
      bind:this={selectAllBox}
      checked={allSelected}
      disabled={busy || !files.length}
      onchange={onToggleAll}
    />
    <span>{selectedFiles.length ? metaText.selectedCount(selectedFiles.length) : metaText.selectAllFiles}</span>
  </label>
  {#if selectedFiles.length}
    <div class="batch-file-actions">
      <button type="button" class="ui-button" data-size="small" disabled={busy} onclick={() => applyOrigin("lab")}>
        {metaText.markLab}
      </button>
      <button
        type="button"
        class="ui-button"
        data-size="small"
        disabled={busy}
        onclick={() => applyOrigin("generated")}
      >
        {metaText.markGenerated}
      </button>
      <button
        type="button"
        class="ui-button danger-btn"
        data-size="small"
        disabled={busy}
        onclick={() => {
          error = "";
          confirmingUnlist = true;
        }}
      >
        {metaText.unlistSelected(selectedFiles.length)}
      </button>
      <button type="button" class="ui-button" data-kind="quiet" data-size="small" disabled={busy} onclick={onClear}>
        {metaText.clearSelection}
      </button>
    </div>
  {/if}
</div>
{#if error}<p class="library-edit-error toolbar-error" role="alert">{error}</p>{/if}
{#if confirmingUnlist && selectedFiles.length}
  <BatchUnlistDialog
    files={selectedFiles}
    {manage}
    cancel={() => {
      confirmingUnlist = false;
    }}
    completed={(msg: string) => {
      confirmingUnlist = false;
      onClear();
      void manage.edited(msg);
    }}
  />
{/if}

<style>
  .person-files-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-2);
    padding: var(--sp-2) var(--sp-4);
    border: 1px solid var(--c-border);
    border-bottom: 0;
    border-radius: var(--v2-r-lg) var(--v2-r-lg) 0 0;
    background: var(--c-surface-2);
  }
  .select-all-label {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-2);
    font-size: var(--fs-sm);
    font-weight: 500;
    cursor: pointer;
  }
  .batch-file-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
  }
  .danger-btn {
    color: var(--c-danger);
    border-color: color-mix(in srgb, var(--c-danger) 45%, var(--c-border));
  }
  .toolbar-error {
    margin: var(--sp-1) 0;
    font-size: var(--fs-sm);
  }
</style>
