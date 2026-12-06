<script lang="ts">
  import { onMount, tick } from "svelte";
  import {
    changeVisibility,
    createPerson,
    LibraryError,
    removePerson,
    savePerson,
    type LibraryAction,
  } from "./library-edit.ts";
  import { message } from "./locale.ts";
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
    saved: (
      message: string,
      options?: { removed?: boolean; undo?: { fileId: string; version: string }; person?: { id: string; name: string } }
    ) => void;
  } = $props();
  const scope = new AbortController();
  let dialog: HTMLDialogElement;
  let confirmTitle = $state<HTMLHeadingElement>();
  let name = $state("");
  let note = $state("");
  let relationship = $state("");
  let removing = $state(false);
  let saving = $state(false);
  let stale = $state(false);
  let error = $state("");
  const isPersonForm = $derived(action.kind === "person" || action.kind === "new_person");
  const title = $derived(
    action.kind === "new_person"
      ? message("next.library.personCreate.title")
      : action.kind === "person"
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
    if (saving || stale || (isPersonForm && !removing && !name.trim())) return;
    saving = true;
    error = "";
    try {
      if (action.kind === "file") {
        const result = await changeVisibility(action.file.id, action.listed, version, scope.signal);
        dialog.close();
        saved(action.listed ? text.fileRestored : text.fileUnlisted, {
          undo: action.listed ? undefined : { fileId: action.file.id, version: result.version },
        });
      } else if (action.kind === "new_person") {
        const trimmed = name.trim();
        const result = await createPerson(trimmed, note.trim(), relationship.trim(), version, scope.signal);
        dialog.close();
        saved(message("next.library.personCreate.createdNamed", { name: trimmed }), {
          person: { id: result.person_id, name: trimmed },
        });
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
      const code = reason instanceof LibraryError ? reason.code : undefined;
      stale = code === "library_changed";
      error = stale
        ? text.libraryChanged
        : code === "library_read_only" && action.kind === "new_person"
          ? message("next.library.personCreate.readOnly")
          : action.kind === "new_person"
            ? message("next.library.personCreate.failed")
            : text.libraryEditFailed;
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
      {#if action.kind === "file"}
        <p><strong>{action.file.name}</strong></p>
        {#if action.file.location}<p class="library-path">{action.file.location}</p>{/if}
        <p>{action.listed ? text.restoreFileHelp : text.unlistFileHelp}</p>
      {:else if removing && action.kind === "person"}
        <p>{text.removePersonHelp(action.person.name)}</p>
      {:else}
        <label>{text.name}<input bind:value={name} maxlength="120" required disabled={saving || stale} /></label>
        <label>
          {text.relationship}<input bind:value={relationship} maxlength="60" disabled={saving || stale} />
        </label>
        <label>{text.note}<input bind:value={note} maxlength="500" disabled={saving || stale} /></label>
        <p>{action.kind === "new_person" ? message("next.library.personCreate.help") : text.personEditHelp}</p>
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
          disabled={saving || (isPersonForm && !removing && !name.trim())}
        >
          {saving
            ? text.saving
            : action.kind === "file"
              ? action.listed
                ? text.restoreFile
                : text.unlistFile
              : action.kind === "new_person"
                ? message("next.library.personCreate.submit")
                : removing
                  ? text.removePerson
                  : text.done}
        </button>
      {/if}
    </footer>
  </form>
</dialog>
