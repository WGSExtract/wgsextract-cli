<script lang="ts">
  import {
    DEV_BUILD_AGE_REFRESH_MS,
    formatDevBuildLeft,
    formatDevBuildRight,
    formatDevBuildTooltip,
    type DevBuildInfo,
  } from "../dev-build-bar.ts";

  let { info }: { info: DevBuildInfo } = $props();
  let nowMs = $state(Date.now());

  const leftText = $derived(formatDevBuildLeft(info));
  const rightText = $derived(formatDevBuildRight(info, nowMs));
  const tooltip = $derived(formatDevBuildTooltip(info));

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
  class="dev-build-bar"
  data-testid="dev-build-bar"
  dir="ltr"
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
    inset-inline: 0;
    bottom: 0;
    z-index: 40;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    height: var(--dev-build-bar-height, 22px);
    padding-inline: 10px;
    background: #facc15;
    color: #1c1917;
    border-top: 1px solid #ca8a04;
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
