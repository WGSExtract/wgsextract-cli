<script lang="ts">
  import { tick } from "svelte";
  import { X } from "@lucide/svelte";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import { navigate } from "../router.ts";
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
  let hiddenForCapture = false;
  let pendingNavigation: string | undefined;

  $effect(() => {
    panel.showModal();
  });

  function discard() {
    const destination = pendingNavigation;
    onClose();
    if (destination) navigate(destination);
  }
  async function requestClose(destination?: string) {
    pendingNavigation = destination;
    if (!dirty) {
      discard();
      return;
    }
    previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    confirming = true;
    await tick();
    keepButton?.focus();
  }
  async function keepEditing() {
    pendingNavigation = undefined;
    confirming = false;
    await tick();
    previousFocus?.focus();
  }
  async function beforeCapture() {
    captureFocus = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    hiddenForCapture = true;
    panel.close();
    await tick();
    // Let the underlying page paint before the screen picker samples it.
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  }
  function afterCapture() {
    panel.showModal();
    hiddenForCapture = false;
    captureFocus?.focus();
  }
  function followInternalLink(event: MouseEvent) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
    if (!link || link.hasAttribute("target") || link.hasAttribute("download")) return;
    const url = new URL(link.getAttribute("href") ?? "", location.href);
    if (url.origin !== location.origin || !/^\/next(?:\/|$)/.test(url.pathname)) return;
    event.preventDefault();
    void requestClose(`${url.pathname}${url.search}${url.hash}`);
  }
  function handleEscape(event: KeyboardEvent) {
    if (!panel?.open || panel.querySelector("dialog[open]")) return;
    if (event.key === "Escape") {
      // Handle Escape before the native close watcher consumes activation. A second
      // native cancel can be non-cancelable even while the draft confirmation is open.
      event.preventDefault();
      event.stopPropagation();
      if (confirming) void keepEditing();
      else void requestClose();
    }
  }
  function trapFocus(event: KeyboardEvent) {
    if (panel.querySelector("dialog[open]") || event.key !== "Tab") return;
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

<svelte:document onkeydown={handleEscape} />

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
  onclose={(event) => {
    if (event.target === panel && !hiddenForCapture) onClose();
  }}
  onkeydown={trapFocus}
  onclick={followInternalLink}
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
        <button class="utility-button" type="button" onclick={discard}>{message("next.settings.reportDiscard")}</button>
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
