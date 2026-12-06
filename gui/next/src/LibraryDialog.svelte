<script lang="ts">
  import { onMount, tick } from "svelte";
  import { changeVisibility, removePerson, savePerson, type LibraryAction } from "./library-edit.ts";
  import PersonRemoveConfirm from "./routes/library/PersonRemoveConfirm.svelte";
  import { metaText, removeOutputsErrorMessage, type RemoveOutputsState } from "./routes/library/metadata-text.ts";
  import { text } from "./strings.ts";

  let {
    action,
    version,
    cancel,
    reload,
    saved,
  }: {
    action: LibraryAction;
    version: string;
    cancel: () => void;
    reload: () => void;
    saved: (message: string, options?: { removed?: boolean; undo?: { fileId: string; version: string } }) => void;
  } = $props();
  const scope = new AbortController();
  let dialog: HTMLDialogElement;
  let confirmTitle = $state<HTMLHeadingElement>();
  let name = $state("");
  let note = $state("");
  let relationship = $state("");
  let firstTested = $state("");
  let removing = $state(false);
  let removeOutputs = $state<RemoveOutputsState>({
    deleteOutputs: false,
    confirmedDelete: false,
    fileIds: [],
    loading: false,
  });
  let saving = $state(false);
  let stale = $state(false);
  let error = $state("");
  const removeBlocked = $derived(
    removing && removeOutputs.deleteOutputs && (!removeOutputs.confirmedDelete || !removeOutputs.fileIds.length)
  );
  const title = $derived(
    action.kind === "person"
      ? removing
        ? text.removePersonTitle
        : action.person.name
      : action.listed
        ? text.restoreFileTitle
        : text.unlistFileTitle
  );

  onMount(() => {
    if (action.kind === "person") {
      name = action.person.name;
      note = action.person.note ?? "";
      relationship = action.person.relationship ?? "";
      firstTested = action.person.first_tested ?? "";
    }
    dialog.showModal();
    return () => scope.abort();
  });

  function dismiss() {
    dialog.close();
    cancel();
  }

  async function confirmRemove() {
    removing = true;
    error = "";
    await tick();
    confirmTitle?.focus();
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (saving || stale || removeBlocked || (action.kind === "person" && !removing && !name.trim())) return;
    saving = true;
    error = "";
    try {
      if (action.kind === "file") {
        const result = await changeVisibility(action.file.id, action.listed, version, scope.signal);
        dialog.close();
        saved(action.listed ? text.fileRestored : text.fileUnlisted, {
          undo: action.listed ? undefined : { fileId: action.file.id, version: result.version },
        });
      } else if (removing) {
        const result = await removePerson(
          action.person.id,
          removeOutputs.deleteOutputs ? (removeOutputs.version ?? version) : version,
          scope.signal,
          removeOutputs.deleteOutputs ? { deleteOutputs: true, deleteFileIds: removeOutputs.fileIds } : undefined
        );
        dialog.close();
        saved(
          removeOutputs.deleteOutputs
            ? metaText.personRemovedWithOutputs(result.deleted?.length ?? removeOutputs.fileIds.length)
            : text.personRemoved,
          { removed: true }
        );
      } else {
        await savePerson(
          action.person.id,
          name.trim(),
          note.trim(),
          relationship.trim(),
          version,
          scope.signal,
          firstTested.trim()
        );
        dialog.close();
        saved(text.personSaved);
      }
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
  aria-labelledby="library-dialog-title"
  oncancel={(event) => {
    event.preventDefault();
    if (!saving) dismiss();
  }}
>
  <form onsubmit={submit} aria-busy={saving}>
    <header>
      <h2 tabindex="-1" bind:this={confirmTitle} id="library-dialog-title">{title}</h2>
    </header>
    <div class="library-dialog-body">
      {#if action.kind === "person"}
        {#if removing}
          <PersonRemoveConfirm
            person={action.person}
            disabled={saving || stale}
            onState={(next: RemoveOutputsState) => {
              removeOutputs = next;
            }}
          />
        {:else}
          <label>{text.name}<input bind:value={name} maxlength="120" required disabled={saving || stale} /></label>
          <label>
            {text.relationship}<input bind:value={relationship} maxlength="60" disabled={saving || stale} />
          </label>
          <label>
            {metaText.firstTested}<input
              bind:value={firstTested}
              maxlength="60"
              placeholder={metaText.firstTestedPlaceholder}
              disabled={saving || stale}
            />
          </label>
          <label>{text.note}<input bind:value={note} maxlength="500" disabled={saving || stale} /></label>
          <p>{text.personEditHelp}</p>
        {/if}
      {:else}
        <p><strong>{action.file.name}</strong></p>
        {#if action.file.location}<p class="library-path">{action.file.location}</p>{/if}
        <p>{action.listed ? text.restoreFileHelp : text.unlistFileHelp}</p>
      {/if}
      {#if error}<p class="library-edit-error" role="alert">{error}</p>{/if}
    </div>
    <footer>
      {#if action.kind === "person" && !removing && !stale}
        <button type="button" class="quiet danger push-start" disabled={saving} onclick={confirmRemove}>
          {text.removePersonFlow}
        </button>
      {/if}
      <button type="button" class="quiet" disabled={saving} onclick={dismiss}>{text.cancel}</button>
      {#if stale}
        <button
          type="button"
          class="primary"
          onclick={() => {
            dialog.close();
            reload();
          }}
        >
          {text.refreshLibrary}
        </button>
      {:else}
        <button
          class="primary"
          class:danger-action={removing || (action.kind === "file" && !action.listed)}
          type="submit"
          disabled={saving || removeBlocked || (action.kind === "person" && !removing && !name.trim())}
        >
          {saving
            ? text.saving
            : action.kind === "file"
              ? action.listed
                ? text.restoreFile
                : text.unlistFile
              : removing
                ? removeOutputs.deleteOutputs
                  ? metaText.removeAndDeleteOutputs
                  : text.removePerson
                : text.done}
        </button>
      {/if}
    </footer>
  </form>
</dialog>
