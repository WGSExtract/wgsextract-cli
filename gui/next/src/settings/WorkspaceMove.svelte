<script lang="ts">
  import { moveWorkspace, pickFolder } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let { workspace, revision, label = t.move, disabled = false, onPending }: {
    workspace: string; revision?: string; label?: string; disabled?: boolean; onPending?: (pending: boolean) => void;
  } = $props();
  let picking = $state(false);
  let destination = $state<string>();
  let moving = $state(false);
  let percent = $state(0);
  let error = $state("");
  const noticeKey = "wgse-workspace-move";
  let notice = $state(readNotice());
  function readNotice() {
    try {
      const state = sessionStorage.getItem(noticeKey);
      sessionStorage.removeItem(noticeKey);
      return state === "remaining" ? t.moveRemaining : state === "moved" ? t.moved : "";
    } catch { return ""; }
  }

  async function pick() {
    picking = true;
    notice = error = "";
    try {
      destination = await pickFolder(t.movePicker, workspace);
      if (destination === workspace) destination = undefined;
      onPending?.(!!destination);
    } catch { error = t.pickError; }
    finally { picking = false; }
  }

  async function move() {
    if (!destination || moving || disabled) return;
    moving = true;
    error = "";
    percent = 0;
    try {
      const result = await moveWorkspace(destination, revision, (value) => { percent = value; });
      try { sessionStorage.setItem(noticeKey, result.remainingSource ? "remaining" : "moved"); }
      catch { /* Reload even if local storage is unavailable. */ }
      location.reload();
    } catch (cause) {
      const code = cause instanceof Error ? cause.message : "";
      error = code.startsWith("linkedFolder:") ? t.moveLinked(code.slice("linkedFolder:".length)) :
        t.moveErrors[code] ?? t.moveError;
      moving = false;
    }
  }
</script>

<div class="workspace-action">
  <div class="utility-spread">
    <code>{workspace}</code>
    <button class="utility-button" type="button" disabled={picking || moving || disabled} onclick={pick}>{label}</button>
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
          <button type="button" class="primary" disabled={disabled} onclick={move}>{t.moveAction}</button>
          <button type="button" class="utility-button" onclick={() => { destination = undefined; error = ""; onPending?.(false); }}>{t.cancel}</button>
        </div>
      {/if}
    </div>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if notice}<p role="status">{notice}</p>{/if}
</div>
