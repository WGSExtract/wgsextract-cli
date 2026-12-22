<script lang="ts">
  import type { Snippet } from "svelte";
  import { CircleHelp } from "@lucide/svelte";
  import { positionFloatingPanel } from "./position-floating-panel.ts";

  let { label, showLabel = false, children }: { label: string; showLabel?: boolean; children: Snippet } = $props();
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
    positionFloatingPanel(trigger, panel);
  }
</script>

<svelte:window onresize={position} />

<div class="help-button">
  <button
    type="button"
    class="ui-button help-trigger"
    data-size="small"
    data-kind="quiet"
    aria-label={label}
    aria-expanded={expanded}
    aria-controls={id}
    aria-haspopup="dialog"
    popovertarget={id}
    bind:this={trigger}
  >
    <CircleHelp size={16} aria-hidden="true" />
    {#if showLabel}<span>{label}</span>{/if}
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
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    font-weight: 400;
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
