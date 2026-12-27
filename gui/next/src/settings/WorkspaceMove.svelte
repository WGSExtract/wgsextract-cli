<script lang="ts">
  import { desktopLocation } from "../desktop-location.ts";
  import { diskSize } from "../library.ts";
  import {
    candidatePlacement,
    DesktopResponseError,
    moveReceiptKey,
    moveWorkspace,
    pickFolder,
    rememberMoveReceipt,
  } from "./api.ts";
  import { storageWarning, type parityText } from "./parity-text.ts";
  import { settingsText as t } from "./strings.ts";
  const { remote } = desktopLocation();
  let {
    workspace,
    workspaceLabel = workspace,
    defaultLabel,
    returnLabel,
    usage,
    warning,
    labels,
    freeBytes,
    revision,
    label: labelProp,
    disabled = false,
    onPending,
  }: {
    workspace: string;
    workspaceLabel?: string;
    defaultLabel?: string;
    returnLabel?: string;
    usage?: string;
    warning?: string;
    labels?: ReturnType<typeof parityText>;
    freeBytes?: number;
    revision?: string;
    label?: string;
    disabled?: boolean;
    onPending?: (pending: boolean) => void;
  } = $props();
  const label = $derived(labelProp ?? t.move);
  let picking = $state(false);
  let destination = $state<{ folder: string | null; label: string }>();
  let moving = $state(false);
  let percent = $state(0);
  let error = $state("");
  let destinationWarning = $state<string>();
  let notice = $state(readNotice());
  let reloadNeeded = $state(false);
  function readNotice() {
    try {
      const saved = sessionStorage.getItem(moveReceiptKey);
      if (saved === "") sessionStorage.removeItem(moveReceiptKey);
      return saved ?? undefined;
    } catch {
      return undefined;
    }
  }

  function dismissNotice() {
    try {
      sessionStorage.removeItem(moveReceiptKey);
    } catch {
      /* Storage can be disabled. */
    }
    notice = undefined;
  }

  async function pick() {
    picking = true;
    onPending?.(true);
    notice = undefined;
    error = "";
    destinationWarning = undefined;
    try {
      const folder = await pickFolder(t.movePicker, workspace);
      destination = folder && folder !== workspace ? { folder, label: folder } : undefined;
      if (labels && destination?.folder) {
        destinationWarning = storageWarning(labels, await candidatePlacement(destination.folder, revision));
      }
    } catch {
      error = t.pickError;
    } finally {
      picking = false;
      onPending?.(!!destination);
    }
  }

  async function move() {
    if (!destination || picking || moving || disabled) return;
    moving = true;
    error = "";
    percent = 0;
    try {
      const result = await moveWorkspace(destination.folder, revision, (value) => {
        percent = value;
      });
      if (!rememberMoveReceipt(result.remainingSource)) {
        notice = result.remainingSource;
        destination = undefined;
        reloadNeeded = true;
        return;
      }
      location.reload();
    } catch (cause) {
      const message = cause instanceof DesktopResponseError ? cause.message : "";
      const moveError = Object.hasOwn(t.moveErrors, message) ? t.moveErrors[message] : undefined;
      error = moveError ?? (message || t.moveError);
      moving = false;
    }
  }
</script>

<div class="workspace-action">
  <div class="utility-spread">
    <div class="workspace-location">
      <code>{workspaceLabel}</code>
      <small>{freeBytes == null ? t.spaceUnknown : t.spaceFree(diskSize(freeBytes / 1e9))}</small>
      {#if usage}<small>{usage}</small>{/if}
      {#if warning}<small class="storage-warning">{warning}</small>{/if}
    </div>
    {#if !remote()}<div class="utility-actions">
        <button
          class="utility-button"
          type="button"
          disabled={picking || moving || disabled || !!destination || !!notice}
          onclick={pick}
        >
          {label}
        </button>
        {#if defaultLabel && returnLabel}
          <button
            class="utility-button"
            type="button"
            disabled={picking || moving || disabled || !!destination || !!notice}
            onclick={() => {
              if (!defaultLabel) return;
              destination = { folder: null, label: defaultLabel };
              error = "";
              destinationWarning = undefined;
              onPending?.(true);
            }}
          >
            {returnLabel}
          </button>
        {/if}
      </div>{/if}
  </div>
  {#if destination}
    <div class="workspace-confirm" role="group" aria-labelledby="workspace-confirm-title">
      <strong id="workspace-confirm-title">{t.moveConfirm}</strong>
      <code class="workspace-destination">{destination.label}</code>
      {#if destinationWarning}<p class="storage-warning" role="status">{destinationWarning}</p>{/if}
      <p>{t.moveConfirmHelp}</p>
      {#if moving}
        <p role="status">{t.moving} <progress max="100" value={percent} aria-label={t.moving}></progress></p>
      {:else}
        <div class="utility-actions">
          <button type="button" class="primary" disabled={disabled || picking} onclick={move}>{t.moveAction}</button>
          <button
            type="button"
            class="utility-button"
            disabled={picking}
            onclick={() => {
              destination = undefined;
              error = "";
              onPending?.(false);
            }}
          >
            {t.cancel}
          </button>
        </div>
      {/if}
    </div>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if notice}
    <div class="workspace-confirm">
      <p role="status">
        {reloadNeeded ? t.moveRemainingBeforeReload : t.moveRemaining}
        <code class="workspace-destination">{notice}</code>
      </p>
      {#if reloadNeeded}
        <button type="button" class="utility-button" onclick={() => location.reload()}>{t.reloadWorkspace}</button>
      {:else}
        <button type="button" class="utility-button" onclick={dismissNotice}>{t.dismissRecovery}</button>
      {/if}
    </div>
  {:else if notice === ""}
    <p role="status">{t.moved}</p>
  {/if}
</div>
