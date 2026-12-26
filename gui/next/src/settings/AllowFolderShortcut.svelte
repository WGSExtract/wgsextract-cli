<script lang="ts">
  import { FolderPlus } from "@lucide/svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { allowedRootsError, updateAllowedRoots, type AllowedRootsChange } from "./allowed-roots.ts";
  import { desktop, pickAllowedFolder, type AllowedFolderPick, type DesktopSettings } from "./api.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    disabled = false,
    defaultPath,
    label: labelProp,
    signal,
    onAllowed,
  }: {
    disabled?: boolean;
    defaultPath?: string;
    label?: string;
    signal?: AbortSignal;
    onAllowed: (folder: string) => void | Promise<void>;
  } = $props();

  const { installed, remote, patchSettings, hasJobs } = desktopLocation();
  const label = $derived(labelProp ?? t.allowAnotherFolder);
  const uid = $props.id();
  const titleId = `allow-folder-title-${uid}`;
  const unmount = new AbortController();
  let pending = $state<{ picked: AllowedFolderPick; settings: DesktopSettings }>();
  let deferred = $state<{ folder: string; settings: DesktopSettings }>();
  let busy = $state(false);
  let stillBusy = $state(false);
  let error = $state("");
  const jobsRunning = $derived(hasJobs?.() ?? false);

  $effect(() => () => unmount.abort());

  function activeSignal() {
    return signal ? AbortSignal.any([signal, unmount.signal]) : unmount.signal;
  }

  async function pick() {
    if (busy || disabled || pending) return;
    const requestSignal = activeSignal();
    busy = true;
    error = "";
    stillBusy = false;
    try {
      const settings = await desktop<DesktopSettings>("next/settings", {}, requestSignal);
      if (requestSignal.aborted) return;
      if (settings.remote || !settings.allowedRoots) {
        error = t.pickError;
        return;
      }
      const picked = await pickAllowedFolder(t.addRoot, defaultPath ?? settings.workspace, requestSignal);
      if (requestSignal.aborted) return;
      if (picked) pending = { picked, settings };
    } catch {
      if (!requestSignal.aborted) error = t.pickError;
    } finally {
      busy = false;
    }
  }

  async function runRootChange(
    settings: DesktopSettings,
    folder: string,
    change: Exclude<AllowedRootsChange, { action: "remove" }>
  ) {
    const requestSignal = activeSignal();
    busy = true;
    error = "";
    stillBusy = false;
    try {
      const { rootsRestartFailed, ...patch } = await updateAllowedRoots(settings, change, requestSignal);
      if (requestSignal.aborted) return;
      patchSettings?.(patch);
      if (change.action === "add") pending = undefined;
      const nextSettings = { ...settings, ...patch };
      if (rootsRestartFailed) {
        deferred = { folder, settings: nextSettings };
        error = t.rootsRestartFailed;
      } else if (patch.rootsRestartRequired) {
        deferred = { folder, settings: nextSettings };
        stillBusy = change.action === "apply";
      } else {
        deferred = undefined;
        await onAllowed(folder);
      }
    } catch (cause) {
      if (!requestSignal.aborted) error = allowedRootsError(cause);
    } finally {
      busy = false;
    }
  }

  function confirm() {
    if (!pending || busy || disabled) return;
    void runRootChange(pending.settings, pending.picked.confirmedCanonicalPath, { action: "add", ...pending.picked });
  }

  function applyPending() {
    if (!deferred || busy || disabled || jobsRunning) return;
    void runRootChange(deferred.settings, deferred.folder, { action: "apply" });
  }
</script>

{#if installed && !remote()}
  <div class="allow-folder-shortcut">
    <button
      type="button"
      class="ui-button"
      data-kind="quiet"
      data-size="small"
      disabled={busy || disabled || !!pending}
      onclick={pick}
    >
      <FolderPlus size={16} aria-hidden="true" />{label}
    </button>
    {#if pending}
      <div class="allow-confirm" role="group" aria-labelledby={titleId}>
        <strong id={titleId}>{t.allowRoot}</strong>
        <code>{pending.picked.confirmedCanonicalPath}</code>
        <p>{t.allowRootHelp}</p>
        <div class="allow-actions">
          <button
            type="button"
            class="ui-button"
            data-kind="primary"
            data-size="small"
            disabled={busy || disabled}
            onclick={confirm}
          >
            {t.allowRootAction}
          </button>
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={busy}
            onclick={() => {
              pending = undefined;
              error = "";
            }}
          >
            {t.cancel}
          </button>
        </div>
      </div>
    {/if}
    {#if deferred}
      <div class="allow-deferred">
        {#if !error}<p role="status">{stillBusy ? t.applyRootsBusy : t.allowFolderDeferred}</p>{/if}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          disabled={busy || disabled || !!pending || jobsRunning}
          onclick={applyPending}
        >
          {t.applyRootsNow}
        </button>
      </div>
    {/if}
    {#if error}<p role="alert">{error}</p>{/if}
  </div>
{/if}

<style>
  .allow-folder-shortcut {
    margin-block: 10px;
  }
  .allow-confirm {
    margin-top: 8px;
    padding: 10px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r-md, 8px);
    background: var(--c-surface-2);
  }
  .allow-confirm code {
    display: block;
    margin-top: 6px;
    overflow-wrap: anywhere;
  }
  .allow-confirm p {
    margin: 8px 0;
  }
  .allow-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .allow-deferred {
    margin-top: 8px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .allow-deferred p {
    margin: 0;
  }
</style>
