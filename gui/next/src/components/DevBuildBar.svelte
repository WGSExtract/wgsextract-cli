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
  let barEl = $state<HTMLDivElement>();
  let nowMs = $state(Date.now());

  const leftText = $derived(formatDevBuildLeft(info));
  const rightText = $derived(formatDevBuildRight(info, nowMs));
  const tooltip = $derived(formatDevBuildTooltip(info));

  function promote() {
    if (!barEl || typeof barEl.showPopover !== "function") return;
    try {
      if (barEl.matches(":popover-open")) barEl.hidePopover();
      barEl.showPopover();
    } catch {
      // Ignore transient popover state transitions (e.g. disconnected element).
    }
  }

  onMount(() => {
    promote();
    if (typeof MutationObserver === "undefined" || !document.body) return;
    const observer = new MutationObserver((records) => {
      for (const record of records) {
        if (record.type === "attributes" && record.target instanceof HTMLDialogElement && record.target.open) {
          promote();
          return;
        }
        if (record.type === "childList") {
          for (const node of record.addedNodes) {
            if (
              node instanceof HTMLDialogElement
                ? node.open
                : node instanceof Element && node.querySelector("dialog[open]") !== null
            ) {
              promote();
              return;
            }
          }
        }
      }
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
        if (barEl?.matches(":popover-open")) barEl.hidePopover();
      } catch {
        // Ignore teardown errors when element is already removed.
      }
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

<style>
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
