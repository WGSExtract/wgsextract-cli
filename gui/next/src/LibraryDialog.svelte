<script lang="ts">
  import { onMount, tick } from "svelte";
  import {
    changeVisibility,
    LibraryError,
    moveFilePerson,
    removePerson,
    savePerson,
    type LibraryAction,
  } from "./library-edit.ts";
  import type { Person } from "./library.ts";
  import { message } from "./locale.ts";
  import { text } from "./strings.ts";

  let {
    action,
    version,
    people = [],
    cancel,
    reload,
    saved,
  }: {
    action: LibraryAction;
    version: string;
    people?: Person[];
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
  let targetPersonId = $state("");
  let newPersonName = $state("");
  let removing = $state(false);
  let saving = $state(false);
  let stale = $state(false);
  let error = $state("");
  const moveTargets = $derived(action.kind === "move" ? people.filter(({ id }) => id !== action.currentPersonId) : []);
  const title = $derived(
    action.kind === "person"
      ? removing
        ? text.removePersonTitle
        : action.person.name
      : action.kind === "move"
        ? message("next.files.movePersonTitle")
        : action.listed
          ? text.restoreFileTitle
          : text.unlistFileTitle
  );

  onMount(() => {
    if (action.kind === "person") {
      name = action.person.name;
      note = action.person.note ?? "";
      relationship = action.person.relationship ?? "";
    } else if (action.kind === "move") {
      targetPersonId = people.find(({ id }) => id !== action.currentPersonId)?.id ?? "";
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
    if (
      saving ||
      stale ||
      (action.kind === "person" && !removing && !name.trim()) ||
      (action.kind === "move" && !targetPersonId && !newPersonName.trim())
    ) {
      return;
    }
    saving = true;
    error = "";
    try {
      if (action.kind === "file") {
        const result = await changeVisibility(action.file.id, action.listed, version, scope.signal);
        dialog.close();
        saved(action.listed ? text.fileRestored : text.fileUnlisted, {
          undo: action.listed ? undefined : { fileId: action.file.id, version: result.version },
        });
      } else if (action.kind === "move") {
        const destination = targetPersonId ? { person_id: targetPersonId } : { name: newPersonName.trim() };
        await moveFilePerson(action.file.id, destination, version, scope.signal);
        dialog.close();
        saved(message("next.files.moved"));
      } else if (removing) {
        await removePerson(action.person.id, version, scope.signal);
        dialog.close();
        saved(text.personRemoved, { removed: true });
      } else {
        await savePerson(action.person.id, name.trim(), note.trim(), relationship.trim(), version, scope.signal);
        dialog.close();
        saved(text.personSaved);
      }
    } catch (reason) {
      if (scope.signal.aborted) return;
      stale = reason instanceof LibraryError && reason.code === "library_changed";
      error = stale ? text.libraryChanged : text.libraryEditFailed;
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
          <p>{text.removePersonHelp(action.person.name)}</p>
        {:else}
          <label>{text.name}<input bind:value={name} maxlength="120" required disabled={saving || stale} /></label>
          <label>
            {text.relationship}<input bind:value={relationship} maxlength="60" disabled={saving || stale} />
          </label>
          <label>{text.note}<input bind:value={note} maxlength="500" disabled={saving || stale} /></label>
          <p>{text.personEditHelp}</p>
        {/if}
      {:else if action.kind === "move"}
        <p><strong>{action.file.name}</strong></p>
        {#if action.file.location}<p class="library-path">{action.file.location}</p>{/if}
        <label>
          {message("next.scan.addToExisting")}
          <select bind:value={targetPersonId} disabled={saving || stale}>
            <option value="">{message("next.scan.createNew")}</option>
            {#each moveTargets as person (person.id)}
              <option value={person.id}>{person.name}</option>
            {/each}
          </select>
        </label>
        {#if !targetPersonId}
          <label>
            {message("next.scan.personName")}
            <input bind:value={newPersonName} maxlength="120" required disabled={saving || stale} />
          </label>
        {/if}
        <p>{message("next.files.movePersonHelp")}</p>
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
          disabled={saving ||
            (action.kind === "person" && !removing && !name.trim()) ||
            (action.kind === "move" && !targetPersonId && !newPersonName.trim())}
        >
          {saving
            ? text.saving
            : action.kind === "file"
              ? action.listed
                ? text.restoreFile
                : text.unlistFile
              : action.kind === "move"
                ? message("next.files.movePersonAction")
                : removing
                  ? text.removePerson
                  : text.done}
        </button>
      {/if}
    </footer>
  </form>
</dialog>
