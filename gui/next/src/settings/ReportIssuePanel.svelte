<script lang="ts">
  import { tick } from "svelte";
  import { X } from "@lucide/svelte";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import type { DesktopSettings } from "./api.ts";
  import ReportIssuePage from "./ReportIssuePage.svelte";

  let {
    state: settings,
    failed,
    retry,
    initialCapture,
    initialDescription,
    initialCaptureError,
    onClose,
  }: {
    state?: DesktopSettings;
    failed: boolean;
    retry: () => void;
    initialCapture?: Blob;
    initialDescription: string;
    initialCaptureError?: string;
    onClose: () => void;
  } = $props();
  let panel: HTMLDialogElement;
  let dirty = $state(false);
  let confirming = $state(false);
  let keepButton = $state<HTMLButtonElement>();
  let previousFocus: HTMLElement | undefined;
  let captureFocus: HTMLElement | undefined;

  $effect(() => {
    panel.showModal();
  });

  async function requestClose() {
    if (!dirty) {
      onClose();
      return;
    }
    previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    confirming = true;
    await tick();
    keepButton?.focus();
  }
  async function keepEditing() {
    confirming = false;
    await tick();
    previousFocus?.focus();
  }
  async function beforeCapture() {
    captureFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    panel.close();
    await tick();
    // Let the underlying page paint before the screen picker samples it.
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  }
  function afterCapture() {
    panel.showModal();
    captureFocus?.focus();
  }
  function trapFocus(event: KeyboardEvent) {
    if (event.key !== "Tab" || panel.querySelector("dialog[open]")) return;
    const items = [
      ...panel.querySelectorAll<HTMLElement>(
        "a[href], button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), summary, [tabindex='0']"
      ),
    ].filter(
      (item) =>
        item.tabIndex >= 0 &&
        item.getClientRects().length > 0 &&
        !item.closest("[inert]") &&
        item.closest("dialog") === panel
    );
    const first = items[0];
    const last = items.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  }
</script>

<dialog
  bind:this={panel}
  class="report-issue-panel"
  aria-label={text.reportIssue}
  oncancel={(event) => {
    if (event.target !== panel) return;
    event.preventDefault();
    if (confirming) void keepEditing();
    else void requestClose();
  }}
  onkeydown={trapFocus}
>
  <div inert={confirming}>
    <div class="panel-actions">
      <button class="ui-button" type="button" aria-label={text.close} onclick={() => void requestClose()}>
        <X size={16} aria-hidden="true" />
      </button>
    </div>
    <ReportIssuePage
      state={settings}
      {failed}
      {retry}
      {initialCapture}
      {initialDescription}
      {initialCaptureError}
      {beforeCapture}
      {afterCapture}
      onDraftChange={(value: boolean) => {
        dirty = value;
      }}
    />
  </div>
  {#if confirming}
    <div class="discard-confirm" role="alertdialog" aria-modal="true" aria-labelledby="report-discard-title">
      <h2 id="report-discard-title">{message("next.settings.reportDiscardTitle")}</h2>
      <div class="utility-actions">
        <button bind:this={keepButton} class="primary" type="button" onclick={() => void keepEditing()}>
          {message("next.settings.reportKeepEditing")}
        </button>
        <button class="utility-button" type="button" onclick={onClose}>{message("next.settings.reportDiscard")}</button>
      </div>
    </div>
  {/if}
</dialog>

<style>
  .report-issue-panel {
    position: fixed;
    inset: 0 0 0 auto;
    margin: 0;
    width: min(760px, 100vw);
    max-width: 100vw;
    height: 100dvh;
    max-height: 100dvh;
    box-sizing: border-box;
    padding: var(--sp-4);
    overflow-y: auto;
    border: 0;
    border-inline-start: 1px solid var(--c-border);
    background: var(--c-surface);
    color: var(--c-text);
  }
  .report-issue-panel::backdrop {
    background: rgb(0 0 0 / 40%);
  }
  .panel-actions {
    display: flex;
    justify-content: flex-end;
  }
  .discard-confirm {
    position: sticky;
    bottom: var(--sp-4);
    padding: var(--sp-4);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    box-shadow: 0 0 0 100vmax rgb(0 0 0 / 40%);
  }
  @media (max-width: 800px) {
    .report-issue-panel {
      width: 100vw;
      border: 0;
    }
  }
</style>
