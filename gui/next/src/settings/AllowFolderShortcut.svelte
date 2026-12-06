<script lang="ts">
  import { FolderPlus } from "@lucide/svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { allowedRootsError, updateAllowedRoots } from "./allowed-roots.ts";
  import { desktop, pickFolder, type DesktopSettings } from "./api.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    disabled = false,
    signal,
    onAllowed,
  }: {
    disabled?: boolean;
    signal?: AbortSignal;
    onAllowed: (folder: string) => void | Promise<void>;
  } = $props();

  const { installed, remote, patchSettings } = desktopLocation();
  const uid = $props.id();
  const titleId = `allow-folder-title-${uid}`;
  const unmount = new AbortController();
  let pending = $state<{ folder: string; settings: DesktopSettings }>();
  let busy = $state(false);
  let deferred = $state(false);
  let error = $state("");

  $effect(() => () => unmount.abort());

  function activeSignal() {
    return signal ? AbortSignal.any([signal, unmount.signal]) : unmount.signal;
  }

  async function pick() {
    if (busy || disabled || pending) return;
    const requestSignal = activeSignal();
    busy = true;
    error = "";
    deferred = false;
    try {
      const settings = await desktop<DesktopSettings>("next/settings", {}, requestSignal);
      if (requestSignal.aborted) return;
      if (settings.remote || !settings.allowedRoots) {
        error = t.pickError;
        return;
      }
      const folder = await pickFolder(t.addRoot, settings.workspace);
      if (requestSignal.aborted) return;
      if (folder) pending = { folder, settings };
    } catch {
      if (!requestSignal.aborted) error = t.pickError;
    } finally {
      busy = false;
    }
  }

  async function confirm() {
    if (!pending || busy || disabled) return;
    const requestSignal = activeSignal();
    const { folder, settings } = pending;
    busy = true;
    error = "";
    deferred = false;
    try {
      const updated = await updateAllowedRoots(settings, { action: "add", folder }, requestSignal);
      if (requestSignal.aborted) return;
      patchSettings?.(updated);
      pending = undefined;
      if (updated.rootsRestartRequired) {
        deferred = true;
      } else {
        await onAllowed(folder);
      }
    } catch (cause) {
      if (!requestSignal.aborted) error = allowedRootsError(cause);
    } finally {
      busy = false;
    }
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
      <FolderPlus size={16} aria-hidden="true" />{t.allowAnotherFolder}
    </button>
    {#if pending}
      <div class="allow-confirm" role="group" aria-labelledby={titleId}>
        <strong id={titleId}>{t.allowRoot}</strong>
        <code>{pending.folder}</code>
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
    {#if deferred}<p role="status">{t.allowFolderDeferred}</p>{/if}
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
</style>
