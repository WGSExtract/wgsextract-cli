<script lang="ts">
  import { diskSize } from "../library.ts";
  import { DesktopResponseError, moveWorkspace, pickFolder } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let {
    workspace,
    workspaceLabel = workspace,
    freeBytes,
    revision,
    label = t.move,
    disabled = false,
    onPending,
  }: {
    workspace: string;
    workspaceLabel?: string;
    freeBytes?: number;
    revision?: string;
    label?: string;
    disabled?: boolean;
    onPending?: (pending: boolean) => void;
  } = $props();
  let picking = $state(false);
  let destination = $state<string>();
  let moving = $state(false);
  let percent = $state(0);
  let error = $state("");
  const noticeKey = "wgse-workspace-move-receipt";
  let notice = $state(readNotice());
  let reloadNeeded = $state(false);
  function readNotice() {
    try {
      const saved = sessionStorage.getItem(noticeKey);
      if (saved === "") sessionStorage.removeItem(noticeKey);
      return saved ?? undefined;
    } catch {
      return undefined;
    }
  }

  function dismissNotice() {
    try {
      sessionStorage.removeItem(noticeKey);
    } catch {
      /* Storage can be disabled. */
    }
    notice = undefined;
  }

  async function pick() {
    picking = true;
    notice = undefined;
    error = "";
    try {
      destination = await pickFolder(t.movePicker, workspace);
      if (destination === workspace) destination = undefined;
      onPending?.(!!destination);
    } catch {
      error = t.pickError;
    } finally {
      picking = false;
    }
  }

  async function move() {
    if (!destination || moving || disabled) return;
    moving = true;
    error = "";
    percent = 0;
    try {
      const result = await moveWorkspace(destination, revision, (value) => {
        percent = value;
      });
      try {
        sessionStorage.setItem(noticeKey, result.remainingSource ?? "");
      } catch {
        if (result.remainingSource) {
          notice = result.remainingSource;
          destination = undefined;
          reloadNeeded = true;
          return;
        }
      }
      location.reload();
    } catch (cause) {
      const message = cause instanceof DesktopResponseError ? cause.message : "";
      error = Object.hasOwn(t.moveErrors, message) ? t.moveErrors[message] : message || t.moveError;
      moving = false;
    }
  }
</script>

<div class="workspace-action">
  <div class="utility-spread">
    <div class="workspace-location">
      <code>{workspaceLabel}</code>
      <small>{freeBytes == null ? t.spaceUnknown : t.spaceFree(diskSize(freeBytes / 1e9))}</small>
    </div>
    <button class="utility-button" type="button" disabled={picking || moving || disabled || !!notice} onclick={pick}>
      {label}
    </button>
  </div>
  {#if destination}
    <div class="workspace-confirm" role="group" aria-labelledby="workspace-confirm-title">
      <strong id="workspace-confirm-title">{t.moveConfirm}</strong>
      <code class="workspace-destination">{destination}</code>
      <p>{t.moveConfirmHelp}</p>
      {#if moving}
        <p role="status">{t.moving} <progress max="100" value={percent} aria-label={t.moving}></progress></p>
      {:else}
        <div class="utility-actions">
          <button type="button" class="primary" {disabled} onclick={move}>{t.moveAction}</button>
          <button
            type="button"
            class="utility-button"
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
