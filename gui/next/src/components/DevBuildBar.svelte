<script lang="ts">
  import { formatDevBuildLabel, formatDevBuildTooltip, type DevBuildInfo } from "../dev-build-bar.ts";

  const AGE_REFRESH_MS = 30_000;

  let { info = __WGSE_DEV_BUILD__ }: { info?: DevBuildInfo | null } = $props();
  let nowMs = $state(Date.now());

  const label = $derived(info ? formatDevBuildLabel(info, nowMs) : "");
  const tooltip = $derived(info ? formatDevBuildTooltip(info) : "");

  $effect(() => {
    if (!info) return;
    nowMs = Date.now();
    const timer = setInterval(() => {
      nowMs = Date.now();
    }, AGE_REFRESH_MS);
    return () => clearInterval(timer);
  });
</script>

{#if info}
  <div
    class="dev-build-bar"
    data-testid="dev-build-bar"
    role="status"
    aria-label="Development build info"
    title={tooltip}
  >
    <span class="dev-build-bar-text">{label}</span>
  </div>
{/if}

<style>
  .dev-build-bar {
    position: fixed;
    inset-inline: 0;
    bottom: 0;
    z-index: 40;
    display: flex;
    align-items: center;
    justify-content: center;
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

  .dev-build-bar-text {
    min-width: 0;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }
</style>
