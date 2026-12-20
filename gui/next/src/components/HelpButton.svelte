<script lang="ts">
  import type { Snippet } from "svelte";

  let { label, children }: { label: string; children: Snippet } = $props();
  const id = $props.id();
  let trigger: HTMLButtonElement;
  let panel: HTMLDivElement;
  let expanded = $state(false);

  $effect(() => {
    if (!expanded) return;
    window.addEventListener("scroll", position, true);
    return () => window.removeEventListener("scroll", position, true);
  });

  function position() {
    if (!expanded) return;
    const rect = trigger.getBoundingClientRect();
    const margin = 8;
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const bottom = window.innerHeight - barHeight - margin;
    panel.style.maxBlockSize = `${Math.max(48, bottom - margin)}px`;
    const left = Math.max(
      margin,
      Math.min(rect.left, document.documentElement.clientWidth - panel.offsetWidth - margin)
    );
    const top = rect.bottom + panel.offsetHeight <= bottom ? rect.bottom : rect.top - panel.offsetHeight;
    panel.style.left = `${left}px`;
    panel.style.top = `${Math.max(margin, Math.min(top, bottom - panel.offsetHeight))}px`;
  }
</script>

<svelte:window onresize={position} />

<div class="help-button">
  <button
    type="button"
    class="ui-button help-trigger"
    data-size="small"
    aria-label={label}
    aria-expanded={expanded}
    aria-controls={id}
    aria-haspopup="dialog"
    popovertarget={id}
    bind:this={trigger}
  >
    <span aria-hidden="true">?</span>
  </button>
  <div
    {id}
    class="help-popover"
    popover="auto"
    role="dialog"
    aria-label={label}
    bind:this={panel}
    ontoggle={(event) => {
      expanded = event.newState === "open";
      position();
    }}
  >
    <h2>{label}</h2>
    {@render children()}
  </div>
</div>

<style>
  .help-button {
    align-self: flex-start;
  }
  .help-trigger {
    min-inline-size: 28px;
    font-weight: 650;
  }
  .help-popover {
    position: fixed;
    inset: auto;
    margin: 0;
    z-index: 20;
    inline-size: min(52ch, calc(100vw - 16px));
    box-sizing: border-box;
    overflow-y: auto;
    overscroll-behavior: contain;
    padding: var(--sp-4);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    font-size: var(--fs-sm);
    line-height: 1.5;
    overflow-wrap: anywhere;
  }
  .help-popover h2 {
    font-size: var(--section-heading-size);
    margin: 0 0 var(--section-heading-gap);
  }
  .help-popover :global(p:last-child),
  .help-popover :global(ul:last-child) {
    margin-block-end: 0;
  }
  @media (max-width: 800px), (pointer: coarse) {
    .help-trigger {
      min-inline-size: var(--touch-target);
      min-block-size: var(--touch-target);
    }
  }
</style>
