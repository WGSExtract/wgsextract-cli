<script lang="ts">
  import { onMount } from "svelte";
  import {
    DEV_BUILD_AGE_REFRESH_MS,
    formatDevBuildLeft,
    formatDevBuildRight,
    formatDevBuildTooltip,
    type DevBuildInfo,
  } from "../dev-build-bar.ts";

  let { info }: { info: DevBuildInfo } = $props();
  let homeAnchor = $state<HTMLSpanElement>();
  let barEl = $state<HTMLDivElement>();
  let nowMs = $state(Date.now());

  const leftText = $derived(formatDevBuildLeft(info));
  const rightText = $derived(formatDevBuildRight(info, nowMs));
  const tooltip = $derived(formatDevBuildTooltip(info));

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
    if (!bar) return;
    const modalStack: HTMLDialogElement[] = [];
    let lastTopModal: HTMLDialogElement | null = null;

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

    const syncLayer = (records: MutationRecord[] = []) => {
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
      } else {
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

    syncLayer();
    if (typeof MutationObserver === "undefined" || !document.body) return;
    const observer = new MutationObserver((records) => {
      syncLayer(records);
    });
    observer.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["open"],
    });
    return () => {
      observer.disconnect();
      try {
        if (bar.matches(":popover-open")) bar.hidePopover();
      } catch {
        // Ignore teardown errors when element is already removed.
      }
      bar.remove();
    };
  });

  $effect(() => {
    void info;
    nowMs = Date.now();
    const timer = setInterval(() => {
      nowMs = Date.now();
    }, DEV_BUILD_AGE_REFRESH_MS);
    return () => clearInterval(timer);
  });
</script>

<span bind:this={homeAnchor} class="dev-build-bar-anchor">
  <div
    bind:this={barEl}
    class="dev-build-bar"
    data-testid="dev-build-bar"
    dir="ltr"
    popover="manual"
    role="status"
    aria-label="Development build info"
    title={tooltip}
  >
    <span class="dev-build-bar-left">{leftText}</span>
    <span class="dev-build-bar-right">{rightText}</span>
  </div>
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

  .dev-build-bar-right {
    flex-shrink: 0;
    white-space: nowrap;
  }
</style>
