<script lang="ts">
  import { tickWhileVisible } from "../poll-visible.ts";
  import { onMount } from "svelte";
  import devBuildCatalogues from "virtual:next-dev-build-catalogues";
  import { activeLocale } from "../locale.ts";
  import {
    DEV_BUILD_AGE_REFRESH_MS,
    copyTextWithFallback,
    devAnnotateSetupText,
    formatDevAnnotationCommand,
    formatDevAnnotationPrompt,
    formatDevBuildLeft,
    formatDevBuildLeftTooltip,
    formatDevBuildRight,
    formatDevBuildRightTooltip,
    isDevAnnotationEnabled,
    isDialogBackdropClick,
    type DevBuildInfo,
  } from "../dev-build-bar.ts";

  const COPY_FEEDBACK_RESET_MS = 2500;
  const instanceId = $props.id();
  const dialogTitleId = `${instanceId}-annotate-setup-title`;

  let { info }: { info: DevBuildInfo } = $props();
  let homeAnchor = $state<HTMLSpanElement>();
  let barEl = $state<HTMLDivElement>();
  let setupBtnEl = $state<HTMLButtonElement>();
  let setupDialogEl = $state<HTMLDialogElement>();
  let nowMs = $state(Date.now());
  let annotationEnabled = $state(false);
  let pageOrigin = $state<string | null>(null);
  let promptCopyState = $state<"idle" | "copied" | "failed">("idle");
  let commandCopyState = $state<"idle" | "copied" | "failed">("idle");

  let promptCopyTimer: ReturnType<typeof setTimeout> | undefined;
  let commandCopyTimer: ReturnType<typeof setTimeout> | undefined;
  let syncLayerNow: (() => void) | null = null;

  const leftText = $derived(formatDevBuildLeft(info, nowMs));
  const leftTooltip = $derived(formatDevBuildLeftTooltip(info));
  const rightText = $derived(formatDevBuildRight(info, nowMs));
  const rightTooltip = $derived(formatDevBuildRightTooltip(info));
  const promptText = $derived(formatDevAnnotationPrompt(pageOrigin));
  const commandText = $derived(formatDevAnnotationCommand(pageOrigin));
  const setupText = $derived(devAnnotateSetupText(devBuildCatalogues, activeLocale()));

  function clearCopyTimers() {
    if (promptCopyTimer !== undefined) {
      clearTimeout(promptCopyTimer);
      promptCopyTimer = undefined;
    }
    if (commandCopyTimer !== undefined) {
      clearTimeout(commandCopyTimer);
      commandCopyTimer = undefined;
    }
  }

  function openSetupDialog(event: MouseEvent) {
    event.stopPropagation();
    pageOrigin = typeof window !== "undefined" ? window.location.origin : null;
    clearCopyTimers();
    promptCopyState = "idle";
    commandCopyState = "idle";
    if (setupDialogEl && !setupDialogEl.open) {
      setupDialogEl.showModal();
    }
  }

  function restoreSetupFocus() {
    syncLayerNow?.();
    if (!annotationEnabled && setupBtnEl?.isConnected && !setupBtnEl.hidden) {
      setupBtnEl.focus();
    }
  }

  function closeSetupDialog() {
    if (setupDialogEl?.open) {
      setupDialogEl.close();
      restoreSetupFocus();
    }
  }

  function handleSetupDialogClose() {
    clearCopyTimers();
    promptCopyState = "idle";
    commandCopyState = "idle";
    restoreSetupFocus();
  }

  async function handleCopyPrompt() {
    const copied = await copyTextWithFallback(promptText, document, setupDialogEl);
    promptCopyState = copied ? "copied" : "failed";
    if (promptCopyTimer !== undefined) clearTimeout(promptCopyTimer);
    promptCopyTimer = setTimeout(() => {
      promptCopyState = "idle";
      promptCopyTimer = undefined;
    }, COPY_FEEDBACK_RESET_MS);
  }

  async function handleCopyCommand() {
    const copied = await copyTextWithFallback(commandText, document, setupDialogEl);
    commandCopyState = copied ? "copied" : "failed";
    if (commandCopyTimer !== undefined) clearTimeout(commandCopyTimer);
    commandCopyTimer = setTimeout(() => {
      commandCopyState = "idle";
      commandCopyTimer = undefined;
    }, COPY_FEEDBACK_RESET_MS);
  }

  function promote(el: HTMLDivElement | undefined = barEl) {
    if (!el || typeof el.showPopover !== "function") return;
    try {
      if (el.matches(":popover-open")) el.hidePopover();
      el.showPopover();
    } catch {
      // Ignore transient popover state transitions (e.g. disconnected element).
    }
  }

  onMount(() => {
    const bar = barEl;
    const anchor = homeAnchor;
    const dialog = setupDialogEl;
    if (!bar) return;
    pageOrigin = window.location.origin;

    const modalStack: HTMLDialogElement[] = [];
    let lastTopModal: HTMLDialogElement | null = null;

    const syncAnnotationState = () => {
      const enabled = isDevAnnotationEnabled(document, window);
      annotationEnabled = enabled;
      if (enabled && dialog?.open) {
        dialog.close();
      }
    };

    const handleDialogClick = (event: MouseEvent) => {
      if (dialog && isDialogBackdropClick(dialog, event)) {
        closeSetupDialog();
      }
    };
    dialog?.addEventListener("click", handleDialogClick);

    const isOpenModal = (dlg: HTMLDialogElement): boolean => {
      if (!dlg.isConnected || !dlg.open) return false;
      try {
        return dlg.matches(":modal");
      } catch {
        return false;
      }
    };

    const promoteModal = (dlg: HTMLDialogElement) => {
      if (!isOpenModal(dlg)) return;
      const existing = modalStack.indexOf(dlg);
      if (existing >= 0) modalStack.splice(existing, 1);
      modalStack.push(dlg);
    };

    const syncLayer = (records: MutationRecord[] = [], scanDom = false) => {
      for (let i = modalStack.length - 1; i >= 0; i -= 1) {
        const dlg = modalStack[i];
        if (!dlg || !isOpenModal(dlg)) modalStack.splice(i, 1);
      }
      if (records.length > 0) {
        for (const record of records) {
          if (record.type === "attributes" && record.target instanceof HTMLDialogElement) {
            if (isOpenModal(record.target)) {
              promoteModal(record.target);
            } else {
              const idx = modalStack.indexOf(record.target);
              if (idx >= 0) modalStack.splice(idx, 1);
            }
          } else if (record.type === "childList") {
            for (const node of record.addedNodes) {
              if (node instanceof HTMLDialogElement) {
                promoteModal(node);
              } else if (node instanceof Element) {
                for (const candidate of node.querySelectorAll("dialog[open]")) {
                  if (candidate instanceof HTMLDialogElement) promoteModal(candidate);
                }
              }
            }
          }
        }
      } else if (scanDom) {
        for (const candidate of document.querySelectorAll("dialog[open]")) {
          if (candidate instanceof HTMLDialogElement) promoteModal(candidate);
        }
      }
      const topModal = modalStack.at(-1) ?? null;
      const desiredParent: Node | null = topModal ?? (anchor?.isConnected ? anchor : null);
      let moved = false;
      if (desiredParent && bar.parentNode !== desiredParent) {
        desiredParent.appendChild(bar);
        moved = true;
      }
      const supportsPopover = typeof bar.showPopover === "function";
      const popoverClosed = supportsPopover && !bar.matches(":popover-open");
      if (moved || topModal !== lastTopModal || popoverClosed) {
        lastTopModal = topModal;
        promote(bar);
      }
    };

    syncLayerNow = () => syncLayer();
    syncAnnotationState();
    syncLayer([], true);
    if (typeof MutationObserver === "undefined" || !document.body) {
      return () => {
        syncLayerNow = null;
        clearCopyTimers();
        dialog?.removeEventListener("click", handleDialogClick);
        if (dialog?.open) dialog.close();
        try {
          bar.hidePopover?.();
        } catch {
          // Ignore teardown errors when element is already removed.
        }
        bar.remove();
      };
    }
    const observer = new MutationObserver((records) => {
      syncLayer(records);
      syncAnnotationState();
    });
    observer.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["open"],
    });
    const barObserver = new MutationObserver(() => {
      syncAnnotationState();
    });
    barObserver.observe(bar, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["data-wgse-annotate-ui", "class"],
    });
    return () => {
      syncLayerNow = null;
      clearCopyTimers();
      observer.disconnect();
      barObserver.disconnect();
      dialog?.removeEventListener("click", handleDialogClick);
      if (dialog?.open) dialog.close();
      try {
        bar.hidePopover?.();
      } catch {
        // Ignore teardown errors when element is already removed.
      }
      bar.remove();
    };
  });

  $effect(() => {
    void info;
    nowMs = Date.now();
    return tickWhileVisible(() => {
      nowMs = Date.now();
    }, DEV_BUILD_AGE_REFRESH_MS);
  });
</script>

<span bind:this={homeAnchor} class="dev-build-bar-anchor">
  <div
    bind:this={barEl}
    class="dev-build-bar"
    data-testid="dev-build-bar"
    data-commit-sha={info.sha}
    data-commit-time={info.commitTime}
    data-deploy-time={info.deployTime}
    dir="ltr"
    popover="manual"
    role="status"
    aria-label="Development build info"
  >
    <span class="dev-build-bar-left" title={leftTooltip}>{leftText}</span>
    {#if !annotationEnabled}
      <button
        bind:this={setupBtnEl}
        type="button"
        class="dev-build-bar-annotate-setup"
        data-wgse-annotate-setup="1"
        aria-haspopup="dialog"
        title={setupText.buttonTitle}
        onclick={openSetupDialog}
      >
        {setupText.buttonLabel}
      </button>
    {/if}
    <span class="dev-build-bar-right" title={rightTooltip}>{rightText}</span>
  </div>

  <dialog
    bind:this={setupDialogEl}
    class="dev-annotate-setup-dialog"
    data-testid="dev-annotate-setup-dialog"
    dir="ltr"
    aria-labelledby={dialogTitleId}
    onclose={handleSetupDialogClose}
  >
    <div class="dev-annotate-setup-content">
      <header class="dev-annotate-setup-header">
        <h2 id={dialogTitleId}>{setupText.dialogTitle}</h2>
        <button type="button" class="dev-annotate-setup-close" aria-label={setupText.close} onclick={closeSetupDialog}>
          ×
        </button>
      </header>
      <div class="dev-annotate-setup-body">
        <p class="dev-annotate-setup-intro">{setupText.intro}</p>
        <section class="dev-annotate-setup-section">
          <div class="dev-annotate-setup-section-head">
            <h3>{setupText.promptHeading}</h3>
            <div class="dev-annotate-setup-copy-row">
              {#if promptCopyState !== "idle"}
                <span class="dev-annotate-setup-feedback" role="status" data-state={promptCopyState}>
                  {promptCopyState === "copied" ? setupText.copied : setupText.copyFailed}
                </span>
              {/if}
              <button
                type="button"
                class="dev-annotate-setup-primary"
                data-testid="dev-annotate-copy-prompt"
                onclick={() => void handleCopyPrompt()}
              >
                {setupText.copyPrompt}
              </button>
            </div>
          </div>
          <pre class="dev-annotate-setup-code" data-testid="dev-annotate-setup-prompt"><code>{promptText}</code></pre>
        </section>
        <section class="dev-annotate-setup-section">
          <div class="dev-annotate-setup-section-head">
            <h3>{setupText.commandHeading}</h3>
            <div class="dev-annotate-setup-copy-row">
              {#if commandCopyState !== "idle"}
                <span class="dev-annotate-setup-feedback" role="status" data-state={commandCopyState}>
                  {commandCopyState === "copied" ? setupText.copied : setupText.copyFailed}
                </span>
              {/if}
              <button
                type="button"
                class="dev-annotate-setup-secondary"
                data-testid="dev-annotate-copy-command"
                onclick={() => void handleCopyCommand()}
              >
                {setupText.copyCommand}
              </button>
            </div>
          </div>
          <pre class="dev-annotate-setup-code dev-annotate-setup-command" data-testid="dev-annotate-setup-command"><code
              >{commandText}</code
            ></pre>
        </section>
      </div>
      <footer class="dev-annotate-setup-footer">
        <button type="button" class="dev-annotate-setup-secondary" onclick={closeSetupDialog}>
          {setupText.close}
        </button>
      </footer>
    </div>
  </dialog>
</span>

<style>
  .dev-build-bar-anchor {
    display: contents;
  }
  .dev-build-bar {
    position: fixed;
    inset: auto 0 0 0;
    z-index: 40;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    width: 100%;
    height: var(--dev-build-bar-height, 22px);
    margin: 0;
    padding: 0 10px;
    box-sizing: border-box;
    border: 0;
    border-top: 1px solid #ca8a04;
    overflow: hidden;
    background: #facc15;
    color: #1c1917;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 500;
    line-height: 1;
    font-variant-numeric: tabular-nums;
    user-select: text;
  }

  .dev-build-bar-left {
    min-width: 0;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .dev-build-bar-annotate-setup {
    display: inline-flex;
    align-items: center;
    flex-shrink: 0;
    height: 17px;
    margin-inline: 8px;
    padding: 0 7px;
    border: 1px solid rgb(28 25 23 / 0.45);
    border-radius: 3px;
    background: rgb(28 25 23 / 0.12);
    color: #1c1917;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 600;
    line-height: 1;
    cursor: pointer;
    white-space: nowrap;
  }

  .dev-build-bar-annotate-setup:hover {
    background: rgb(28 25 23 / 0.24);
  }

  .dev-build-bar-annotate-setup:focus-visible {
    outline: 2px solid #1c1917;
    outline-offset: 1px;
  }

  .dev-build-bar-right {
    flex-shrink: 0;
    white-space: nowrap;
  }

  .dev-annotate-setup-dialog {
    width: min(640px, calc(100vw - 32px));
    max-block-size: calc(100dvh - var(--dev-build-bar-height, 0px) - 32px);
    padding: 0;
    border: 1px solid var(--c-border, #dcd9d0);
    border-radius: var(--r-lg, 12px);
    background: var(--c-surface, #ffffff);
    color: var(--c-text, #14182a);
    font-family: var(--font-sans);
    box-shadow: var(--shadow-2, 0 4px 14px rgb(0 0 0 / 0.25));
    overflow: hidden;
  }

  .dev-annotate-setup-dialog::backdrop {
    background: var(--c-overlay, rgb(17 26 46 / 0.5));
  }

  .dev-annotate-setup-content {
    display: flex;
    flex-direction: column;
    max-block-size: calc(100dvh - var(--dev-build-bar-height, 0px) - 32px);
  }

  .dev-annotate-setup-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 16px 20px;
    border-bottom: 1px solid var(--c-border, #dcd9d0);
  }

  .dev-annotate-setup-header h2 {
    margin: 0;
    font-size: 17px;
    font-weight: 600;
    line-height: 1.25;
  }

  .dev-annotate-setup-close {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    padding: 0;
    border: 1px solid var(--c-border-strong, #b5b1a4);
    border-radius: 6px;
    background: var(--c-surface-2, #efede7);
    color: var(--c-text, #14182a);
    font-size: 16px;
    line-height: 1;
    cursor: pointer;
  }

  .dev-annotate-setup-close:hover {
    background: var(--c-surface-3, #e4e1d9);
  }

  .dev-annotate-setup-body {
    display: grid;
    gap: 16px;
    padding: 16px 20px;
    overflow-y: auto;
  }

  .dev-annotate-setup-intro {
    margin: 0;
    color: var(--c-text-2, #434859);
    font-size: 13px;
    line-height: 1.5;
  }

  .dev-annotate-setup-section {
    display: grid;
    gap: 8px;
  }

  .dev-annotate-setup-section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .dev-annotate-setup-section-head h3 {
    margin: 0;
    font-size: 13px;
    font-weight: 600;
    color: var(--c-text, #14182a);
  }

  .dev-annotate-setup-copy-row {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }

  .dev-annotate-setup-feedback {
    font-size: 12px;
    font-weight: 600;
    color: var(--c-success, #17703f);
  }

  .dev-annotate-setup-feedback[data-state="failed"] {
    color: var(--c-danger, #b3261e);
  }

  .dev-annotate-setup-code {
    margin: 0;
    padding: 12px;
    border: 1px solid var(--c-border-strong, #b5b1a4);
    border-radius: 8px;
    background: var(--c-surface-2, #efede7);
    color: var(--c-text, #14182a);
    font-family: var(--font-mono);
    font-size: 12px;
    line-height: 1.5;
    white-space: pre-wrap;
    word-break: break-word;
    user-select: all;
  }

  .dev-annotate-setup-command {
    overflow-x: auto;
    white-space: pre;
    word-break: normal;
  }

  .dev-annotate-setup-primary,
  .dev-annotate-setup-secondary {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 30px;
    padding: 5px 12px;
    border-radius: 6px;
    font-family: var(--font-sans);
    font-size: 12px;
    font-weight: 600;
    line-height: 1.2;
    cursor: pointer;
  }

  .dev-annotate-setup-primary {
    border: 1px solid var(--v2-act, #14182a);
    background: var(--v2-act, #14182a);
    color: var(--v2-on-act, #ffffff);
  }

  .dev-annotate-setup-primary:hover {
    border-color: var(--v2-act-hover, #2b3152);
    background: var(--v2-act-hover, #2b3152);
  }

  .dev-annotate-setup-secondary {
    border: 1px solid var(--c-border-strong, #b5b1a4);
    background: var(--c-surface-2, #efede7);
    color: var(--c-text, #14182a);
  }

  .dev-annotate-setup-secondary:hover {
    background: var(--c-surface-3, #e4e1d9);
  }

  .dev-annotate-setup-primary:focus-visible,
  .dev-annotate-setup-secondary:focus-visible,
  .dev-annotate-setup-close:focus-visible {
    outline: 2px solid var(--c-focus, #1f4fc4);
    outline-offset: 2px;
  }

  .dev-annotate-setup-footer {
    display: flex;
    justify-content: flex-end;
    padding: 12px 20px;
    border-top: 1px solid var(--c-border, #dcd9d0);
  }
</style>
