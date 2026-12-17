<script lang="ts">
  import { message } from "../locale.ts";
  import { tick } from "svelte";
  import { resolveWorkspaceDisplayPath } from "../../../app/shared/workspace-paths.ts";
  import {
    candidatePlacement,
    desktop,
    DesktopResponseError,
    moveWorkspace,
    pickFolder,
    rememberMoveReceipt,
    type DesktopSettings,
  } from "./api.ts";
  import { folderCanReset, samePickedFolder, type FolderSetting } from "./folders.ts";
  import { formatSetting, storageWarning, type parityText } from "./parity-text.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    setting,
    settings,
    labels,
    disabled,
    usage,
    warning,
    changed,
    pending,
  }: {
    setting: FolderSetting;
    settings: DesktopSettings;
    labels: ReturnType<typeof parityText>;
    disabled: boolean;
    usage?: string;
    warning?: string;
    changed: (patch: Partial<DesktopSettings>) => void;
    pending: (pending: boolean) => void;
  } = $props();
  const current = $derived(settings.values[setting] ?? "");
  const roots = $derived({ users: settings.workspace, bundle: settings.bundleWorkspace });
  const displayCurrent = $derived(resolveWorkspaceDisplayPath(current, roots));
  const titleId = $props.id();
  let chooseButton = $state<HTMLButtonElement>();
  let confirmation: HTMLElement | undefined = $state();
  let destination = $state<string>();
  const displayDestination = $derived(
    destination ? resolveWorkspaceDisplayPath(destination, roots) : labels.folderDefault
  );
  let working = $state<"pick" | "save" | "move">();
  let error = $state("");
  let destinationWarning = $state<string>();
  let saved = $state(false);
  let recovery = $state<string>();
  let percent = $state(0);
  let typed = $state("");
  const editable = $derived(!settings.remote || setting === "temp_directory" || setting === "log_dir");

  async function review(folder: string) {
    destinationWarning = undefined;
    destination = folder;
    await tick();
    confirmation?.focus();
    if (folder)
      destinationWarning = storageWarning(labels, await candidatePlacement(folder, settings.workspaceRevision));
  }

  async function choose() {
    working = "pick";
    pending(true);
    error = "";
    saved = false;
    try {
      const selected = await pickFolder(
        formatSetting(labels.chooseNamed, "folder", labels[setting]),
        current || settings.workspace
      );
      if (selected && !samePickedFolder(selected, current, settings.workspace, settings.bundleWorkspace)) {
        await review(selected);
      }
    } catch {
      error = t.pickError;
    } finally {
      working = undefined;
      if (destination === undefined) pending(false);
    }
  }

  async function close() {
    destination = undefined;
    pending(false);
    await tick();
    chooseButton?.focus();
  }

  async function apply(move: boolean) {
    if (destination === undefined || working || disabled) return;
    working = move ? "move" : "save";
    error = "";
    percent = 0;
    const { path, target, workspaceRevision } = settings;
    try {
      if (move && destination) {
        const result = await moveWorkspace(
          destination,
          workspaceRevision,
          (progress) => {
            percent = progress;
          },
          {
            key: setting,
            expected: { path, target, value: current },
          }
        );
        if (rememberMoveReceipt(result.remainingSource)) location.reload();
        else {
          recovery = result.remainingSource;
          destination = undefined;
        }
      } else {
        const { values } = await desktop<Pick<DesktopSettings, "values">>(
          "next/settings/save",
          { path, target, values: { [setting]: destination }, expected: { [setting]: current } },
          undefined,
          workspaceRevision
        );
        changed({ values });
        saved = true;
        working = undefined;
        await close();
      }
    } catch (cause) {
      const message = cause instanceof DesktopResponseError ? cause.message : "";
      const moveError = Object.hasOwn(t.moveErrors, message) ? t.moveErrors[message] : undefined;
      error = moveError ?? (move && message ? message : labels.folderSaveError);
      working = undefined;
    }
  }
</script>

<div class="utility-field" role="group" aria-label={labels[setting]}>
  <span>
    {labels[setting]}
    {#if setting === "output_directory"}<small>{t.outputHelp}</small>{/if}
    {#if setting === "temp_directory"}<small>{t.tempHelp}</small>{/if}
  </span>
  <div class="workspace-action">
    <div class="utility-spread">
      <div class="workspace-location">
        {#if displayCurrent}<code>{displayCurrent}</code>{:else}<small>{labels.folderDefault}</small>{/if}
        {#if usage}<small>{usage}</small>{/if}
        {#if warning}<small class="storage-warning">{warning}</small>{/if}
      </div>
      {#if editable}<div class="utility-actions">
          {#if settings.remote}
            <form
              class="utility-actions folder-path-form"
              onsubmit={(event) => {
                event.preventDefault();
                const selected = typed.trim();
                if (!selected || samePickedFolder(selected, current, settings.workspace, settings.bundleWorkspace))
                  return;
                pending(true);
                saved = false;
                error = "";
                void review(selected);
              }}
            >
              <input
                class="tool-input folder-path-input"
                type="text"
                aria-label={message("next.settings.serverFolderPath")}
                placeholder={message("next.settings.folderPathPlaceholder")}
                bind:value={typed}
                disabled={disabled || !!working || destination !== undefined}
              />
              <button
                class="utility-button"
                type="submit"
                disabled={disabled || !!working || !typed.trim() || destination !== undefined}
              >
                {labels.choose}
              </button>
            </form>
          {:else}
            <button
              bind:this={chooseButton}
              class="utility-button"
              type="button"
              disabled={disabled || !!working || destination !== undefined}
              onclick={choose}
            >
              {labels.choose}
            </button>
          {/if}
          {#if current && folderCanReset(setting)}
            <button
              class="utility-button"
              type="button"
              disabled={disabled || !!working || destination !== undefined}
              onclick={() => {
                pending(true);
                error = "";
                saved = false;
                void review("");
              }}
            >
              {labels.useDefault}
            </button>
          {/if}
        </div>{/if}
    </div>
    {#if destination !== undefined}
      <div class="workspace-confirm" role="group" aria-labelledby={titleId} tabindex="-1" bind:this={confirmation}>
        <strong id={titleId}>{formatSetting(labels.changeFolder, "folder", labels[setting])}</strong>
        <code class="workspace-destination">{displayDestination}</code>
        {#if destinationWarning}<p class="storage-warning" role="status">{destinationWarning}</p>{/if}
        {#if current && destination}
          <p>{labels.folderDecision}</p>
          <small>{labels.sameVolume}</small>
        {:else}
          <p>{labels.resetHelp}</p>
        {/if}
        {#if working === "move"}
          <p role="status">
            {labels.movingFolder}
            <progress max="100" value={percent} aria-label={labels.movingFolder}></progress>
          </p>
        {:else}
          <div class="utility-actions">
            {#if current && destination}
              <button class="utility-button" type="button" disabled={disabled || !!working} onclick={() => apply(true)}>
                {labels.moveContents}
              </button>
            {/if}
            <button class="utility-button" type="button" disabled={disabled || !!working} onclick={() => apply(false)}>
              {labels.changeOnly}
            </button>
            <button
              class="utility-button"
              type="button"
              disabled={!!working}
              onclick={() => {
                error = "";
                void close();
              }}
            >
              {t.cancel}
            </button>
          </div>
        {/if}
      </div>
    {/if}
    {#if saved}<p role="status">{labels.folderSaved}</p>{/if}
    {#if error}<p role="alert">{error}</p>{/if}
    {#if recovery}
      <p role="status">{t.moveRemainingBeforeReload} <code class="workspace-destination">{recovery}</code></p>
      <button class="utility-button" type="button" onclick={() => location.reload()}>{t.reloadWorkspace}</button>
    {/if}
  </div>
</div>

<style>
  .folder-path-form {
    flex: 1 1 16rem;
    gap: 8px;
  }
  .folder-path-input {
    flex: 1 1 12rem;
    min-width: 0;
  }
</style>
