<script lang="ts">
  import { onMount } from "svelte";
  import { changeFilesVisibility } from "../../library-edit.ts";
  import type { GenomeFile } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { metaText, removeOutputsErrorMessage, type LibraryManage } from "./metadata-text.ts";

  let {
    files,
    manage,
    cancel,
    completed,
  }: {
    files: GenomeFile[];
    manage: LibraryManage;
    cancel: () => void;
    completed: (message: string) => void;
  } = $props();

  const scope = new AbortController();
  let dialog: HTMLDialogElement;
  let cancelButton: HTMLButtonElement;
  let saving = $state(false);
  let stale = $state(false);
  let error = $state("");

  onMount(() => {
    dialog.showModal();
    cancelButton?.focus();
    return () => scope.abort();
  });

  function dismiss() {
    dialog.close();
    cancel();
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (saving || stale || !files.length) return;
    saving = true;
    error = "";
    try {
      await changeFilesVisibility(
        files.map((file) => file.id),
        false,
        manage.version,
        scope.signal
      );
      dialog.close();
      completed(metaText.batchUnlisted(files.length));
    } catch (reason) {
      if (scope.signal.aborted) return;
      const mapped = removeOutputsErrorMessage(reason);
      stale = mapped.stale;
      error = mapped.message;
    } finally {
      saving = false;
    }
  }
</script>

<dialog
  bind:this={dialog}
  class="library-dialog"
  aria-labelledby="batch-unlist-title"
  oncancel={(event) => {
    event.preventDefault();
    if (!saving) dismiss();
  }}
>
  <form onsubmit={submit} aria-busy={saving}>
    <header>
      <h2 id="batch-unlist-title">{metaText.batchUnlistTitle(files.length)}</h2>
    </header>
    <div class="library-dialog-body">
      <p>{metaText.batchUnlistHelp}</p>
      <ul class="batch-unlist-files">
        {#each files as file (file.id)}
          <li>
            <strong><bdi>{file.name}</bdi></strong>
            {#if file.location}<span class="library-path"><bdi>{file.location}</bdi></span>{/if}
          </li>
        {/each}
      </ul>
      {#if error}<p class="library-edit-error" role="alert">{error}</p>{/if}
    </div>
    <footer>
      <button type="button" class="quiet" bind:this={cancelButton} disabled={saving} onclick={dismiss}>
        {text.cancel}
      </button>
      {#if stale}
        <button
          type="button"
          class="primary"
          onclick={() => {
            dialog.close();
            manage.reload();
          }}
        >
          {text.refreshLibrary}
        </button>
      {:else}
        <button type="submit" class="primary danger-action" disabled={saving}>
          {saving ? text.saving : metaText.batchUnlistConfirm}
        </button>
      {/if}
    </footer>
  </form>
</dialog>

<style>
  .batch-unlist-files {
    margin: 0;
    padding-inline-start: 1.2em;
    max-block-size: 12rem;
    overflow-y: auto;
    display: grid;
    gap: var(--sp-2);
    font-size: var(--fs-sm);
  }
  .batch-unlist-files li {
    display: grid;
    gap: 2px;
  }
</style>
