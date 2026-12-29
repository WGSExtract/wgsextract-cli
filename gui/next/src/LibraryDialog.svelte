<script lang="ts">
  import { FolderOpen } from "@lucide/svelte";
  import { onMount } from "svelte";
  import Avatar from "./components/Avatar.svelte";
  import { extractFileActionError } from "./components/artifact-actions.ts";
  import { desktopFetch } from "./desktop-api.ts";
  import { desktopLocation } from "./desktop-location.ts";
  import {
    changeVisibility,
    createPerson,
    LibraryError,
    moveFilePerson,
    removePerson,
    savePerson,
    type LibraryAction,
  } from "./library-edit.ts";
  import type { Person } from "./library.ts";
  import { useLibraryCatalog } from "./library-catalog-context.ts";
  import { ownershipProblem } from "./library-limit.ts";
  import { message } from "./locale.ts";
  import PersonRemoveConfirm from "./routes/library/PersonRemoveConfirm.svelte";
  import { metaText, removeOutputsErrorMessage, type RemoveOutputsState } from "./routes/library/metadata-text.ts";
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
    saved: (
      message: string,
      options?: { removed?: boolean; undo?: { fileId: string; version: string }; person?: { id: string; name: string } }
    ) => void;
  } = $props();
  const { localDesktop, remote } = desktopLocation();
  const catalog = useLibraryCatalog();
  const scope = new AbortController();
  let dialog: HTMLDialogElement;
  let confirmTitle = $state<HTMLHeadingElement>();
  let name = $state("");
  let note = $state("");
  let relationship = $state("");
  let firstTested = $state("");
  let targetPersonId = $state("");
  let newPersonName = $state("");
  const removing = $derived(action.kind === "remove_person");
  let removeOutputs = $state<RemoveOutputsState>({
    deleteOutputs: false,
    fileIds: [],
    loading: false,
  });
  let saving = $state(false);
  let revealing = $state(false);
  let revealError = $state("");
  let stale = $state(false);
  let deleted = $state<string[]>([]);
  let error = $state("");
  const isPersonForm = $derived(action.kind === "person" || action.kind === "new_person");
  const removeBlocked = $derived(removing && removeOutputs.deleteOutputs && !removeOutputs.fileIds.length);
  const moveBlocked = $derived(action.kind === "move" && !targetPersonId && !newPersonName.trim());
  const moveTargets = $derived(
    action.kind === "move"
      ? people.filter(
          ({ id }) => catalog.truncated() || action.file.ownership_conflict || id !== action.currentPersonId
        )
      : []
  );
  const localFilePath = $derived(
    action.kind === "file" || action.kind === "move"
      ? !remote() && localDesktop()
        ? (action.file.location ?? action.file.path)
        : undefined
      : undefined
  );
  const canRevealFile = $derived(
    action.kind === "file" &&
      !action.listed &&
      Boolean(localFilePath) &&
      action.file.status !== "being_made" &&
      action.file.status !== "online_only" &&
      /^[a-f0-9]{64}$/.test(action.file.id)
  );
  const title = $derived(
    action.kind === "new_person"
      ? message("next.library.personCreate.title")
      : action.kind === "remove_person"
        ? text.removePersonTitle
        : action.kind === "person"
          ? action.person.name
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
      firstTested = action.person.first_tested ?? "";
    } else if (action.kind === "move") {
      targetPersonId = action.file.ownership_conflict
        ? (action.currentPersonId ?? "")
        : (moveTargets.find(({ id }) => id !== action.currentPersonId)?.id ?? "");
    }
    dialog.showModal();
    if (removing) confirmTitle?.focus();
    return () => scope.abort();
  });

  function dismiss() {
    dialog.close();
    cancel();
  }

  async function revealFile() {
    if (action.kind !== "file" || !canRevealFile || revealing) return;
    revealing = true;
    revealError = "";
    try {
      const response = await desktopFetch(`/api/next/files/library/${action.file.id}/reveal`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        signal: scope.signal,
      });
      if (!response.ok) {
        const body: unknown = await response.json().catch(() => undefined);
        revealError = extractFileActionError(body) ?? message("next.shell.browseFailed");
        return;
      }
      await response.body?.cancel();
    } catch {
      if (!scope.signal.aborted) revealError = message("next.shell.browseFailed");
    } finally {
      revealing = false;
    }
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (saving || stale || removeBlocked || moveBlocked || (isPersonForm && !name.trim())) return;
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
      } else if (action.kind === "new_person") {
        const trimmed = name.trim();
        const result = await createPerson(trimmed, note.trim(), relationship.trim(), version, scope.signal);
        dialog.close();
        saved(message("next.library.personCreate.createdNamed", { name: trimmed }), {
          person: { id: result.person_id, name: trimmed },
        });
      } else if (action.kind === "remove_person") {
        await removePerson(
          action.person.id,
          removeOutputs.deleteOutputs ? (removeOutputs.version ?? version) : version,
          scope.signal,
          removeOutputs.deleteOutputs ? { deleteOutputs: true, deleteFileIds: removeOutputs.fileIds } : undefined
        );
        dialog.close();
        saved(
          removeOutputs.deleteOutputs
            ? metaText.personRemovedWithOutputs(removeOutputs.fileIds.length)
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
      if (
        action.kind === "move" &&
        reason instanceof LibraryError &&
        (reason.code === "library_truncated" || reason.code === "ownership_restore_failed")
      ) {
        stale = reason.code === "ownership_restore_failed";
        error = ownershipProblem(reason);
      } else if (action.kind === "move" && reason instanceof LibraryError && reason.code === "file_unlisted") {
        error = text.addUnlisted;
      } else if (action.kind === "new_person") {
        const code = reason instanceof LibraryError ? reason.code : undefined;
        stale = code === "library_changed" || code === "library_saved_refresh_required";
        error =
          code === "library_saved_refresh_required"
            ? text.librarySavedRefreshRequired
            : stale
              ? text.libraryChanged
              : code === "library_read_only"
                ? message("next.library.personCreate.readOnly")
                : message("next.library.personCreate.failed");
      } else {
        const mapped = removeOutputsErrorMessage(reason);
        if (removing && reason instanceof LibraryError && reason.deleted?.length) {
          deleted = reason.deleted;
        }
        stale = mapped.stale || deleted.length > 0;
        error = mapped.message;
      }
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
    <header class="dialog-header">
      {#if action.kind === "person" || action.kind === "remove_person"}<Avatar
          person={action.person}
          size={64}
          class="dialog-avatar"
        />{/if}
      <h2 tabindex="-1" bind:this={confirmTitle} id="library-dialog-title">{title}</h2>
    </header>
    <div class="library-dialog-body">
      {#if action.kind === "move"}
        <p><strong><bdi>{action.file.name}</bdi></strong></p>
        {#if localFilePath}<p class="library-path"><bdi>{localFilePath}</bdi></p>{/if}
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
      {:else if action.kind === "file"}
        <p><strong><bdi>{action.file.name}</bdi></strong></p>
        {#if localFilePath}<p class="library-path"><bdi>{localFilePath}</bdi></p>{/if}
        {#if action.listed}
          <p>{text.restoreFileHelp}</p>
        {:else}
          <p>{text.unlistFileHelp}</p>
          <p>{text.unlistFileDeleteInstructions}</p>
          {#if canRevealFile}
            <div class="unlist-reveal-row">
              <button
                type="button"
                class="ui-button"
                data-size="small"
                disabled={saving || revealing}
                onclick={revealFile}
              >
                <FolderOpen size={16} aria-hidden="true" />
                {message("next.ui.jobs.resultFiles.show-in-folder")}
              </button>
            </div>
          {/if}
          {#if revealError}<p class="library-edit-error" role="alert">{revealError}</p>{/if}
        {/if}
      {:else if action.kind === "remove_person"}
        {#if !deleted.length}
          <PersonRemoveConfirm
            person={action.person}
            disabled={saving || stale}
            onState={(next: RemoveOutputsState) => {
              removeOutputs = next;
            }}
          />
        {/if}
      {:else}
        <label>{text.name}<input bind:value={name} maxlength="120" required disabled={saving || stale} /></label>
        <label>
          {text.relationship}<input bind:value={relationship} maxlength="60" disabled={saving || stale} />
        </label>
        {#if action.kind === "person"}
          <label>
            {metaText.firstTested}<input
              bind:value={firstTested}
              maxlength="60"
              placeholder={metaText.firstTestedPlaceholder}
              disabled={saving || stale}
            />
          </label>
        {/if}
        <label>{text.note}<input bind:value={note} maxlength="500" disabled={saving || stale} /></label>
        {#if action.kind === "new_person"}<p>{message("next.library.personCreate.help")}</p>{/if}
      {/if}
      {#if deleted.length}
        <div class="library-edit-error" role="alert">
          <p>{error}</p>
          <p>{message("next.libraryMeta.deletedBeforeError")}</p>
          <ul>
            {#each deleted as path (path)}
              <li class="library-path"><bdi>{path}</bdi></li>
            {/each}
          </ul>
        </div>
      {:else if error}
        <p class="library-edit-error" role="alert">{error}</p>
      {/if}
    </div>
    <footer>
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
          disabled={saving || removeBlocked || moveBlocked || (isPersonForm && !name.trim())}
        >
          {saving
            ? text.saving
            : action.kind === "file"
              ? action.listed
                ? text.restoreFile
                : text.unlistFile
              : action.kind === "move"
                ? message("next.files.movePersonAction")
                : action.kind === "new_person"
                  ? message("next.library.personCreate.submit")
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

<style>
  .dialog-header {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .dialog-header :global(.dialog-avatar) {
    width: 28px;
    height: 28px;
    font-weight: 650;
  }
  .unlist-reveal-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
  }
</style>
