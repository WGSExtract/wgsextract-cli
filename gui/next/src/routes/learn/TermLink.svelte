<script lang="ts">
  import { message } from "../../locale.ts";
  import type { Snippet } from "svelte";
  import glossary from "./content/glossary.json";
  import { learnHref } from "./routes.ts";
  import { learnSite } from "./site-mode.ts";

  let {
    term,
    definition,
    mode = "link",
    children,
  }: {
    term: keyof typeof glossary;
    definition?: string;
    mode?: "link" | "tooltip";
    children?: Snippet;
  } = $props();
  const site = learnSite();
  const instanceId = $props.id();
  const tooltipId = `${instanceId}-definition`;
  const definitionText = $derived(definition ?? message(glossary[term].short));
  let wrapper: HTMLSpanElement;
  let trigger = $state<HTMLElement>();
  let tooltip = $state<HTMLSpanElement>();
  let hovered = $state(false);
  let focused = $state(false);
  let pinned = $state(false);
  let dismissed = $state(false);
  let pointerDown = false;
  const visible = $derived((pinned || hovered || focused) && !dismissed);

  function position() {
    if (!trigger || !tooltip) return;
    const rect = trigger.getBoundingClientRect();
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const margin = 8;
    const availableBottom = window.innerHeight - barHeight - margin;
    const maxHeight = Math.max(48, availableBottom - margin);
    tooltip.style.maxBlockSize = `${maxHeight}px`;
    const { offsetWidth, offsetHeight } = tooltip;
    const viewportWidth = document.documentElement.clientWidth;
    const left = Math.max(margin, Math.min(rect.left, viewportWidth - offsetWidth - margin));
    const top = rect.bottom + offsetHeight <= availableBottom ? rect.bottom : rect.top - offsetHeight;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${Math.max(margin, Math.min(top, availableBottom - offsetHeight))}px`;
  }

  function toggleTooltip() {
    pointerDown = false;
    if (pinned || focused) {
      pinned = false;
      hovered = false;
      focused = false;
      dismissed = true;
    } else {
      pinned = true;
      dismissed = false;
    }
  }

  $effect(() => {
    if (!visible || !tooltip) return;
    position();
    function dismissKey(event: KeyboardEvent) {
      if (event.key === "Escape") {
        pinned = false;
        focused = false;
        dismissed = true;
      }
    }
    function dismissOutside(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Node && !wrapper.contains(target)) {
        pinned = false;
        hovered = false;
        focused = false;
        dismissed = false;
      }
    }
    window.addEventListener("keydown", dismissKey);
    window.addEventListener("pointerdown", dismissOutside, true);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      window.removeEventListener("keydown", dismissKey);
      window.removeEventListener("pointerdown", dismissOutside, true);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  });
</script>

<span
  class="term-wrap"
  role="presentation"
  bind:this={wrapper}
  onpointerenter={(event) => {
    if (event.pointerType === "touch") return;
    hovered = true;
    dismissed = false;
  }}
  onpointerleave={(event) => {
    if (event.pointerType === "touch") return;
    hovered = false;
    if (!pinned && !focused) dismissed = false;
  }}
>
  {#if mode === "tooltip" && !site}
    <button
      type="button"
      class="term-link"
      aria-expanded={visible}
      aria-describedby={visible ? tooltipId : undefined}
      bind:this={trigger}
      onpointerdown={() => {
        pointerDown = true;
      }}
      onfocus={() => {
        if (!pointerDown) {
          focused = true;
          dismissed = false;
        }
        pointerDown = false;
      }}
      onblur={() => {
        focused = false;
        pinned = false;
        if (!hovered) dismissed = false;
        pointerDown = false;
      }}
      onclick={toggleTooltip}
    >
      {#if children}{@render children()}{:else}{message(glossary[term].term)}{/if}
    </button>
  {:else}
    <a
      class="term-link"
      href={site ? site.glossaryHref(term) : learnHref("glossary", term)}
      title={site ? definitionText : undefined}
      aria-describedby={visible ? tooltipId : undefined}
      bind:this={trigger}
      onfocus={() => {
        focused = true;
        dismissed = false;
      }}
      onblur={() => {
        focused = false;
        if (!hovered) dismissed = false;
      }}
    >
      {#if children}{@render children()}{:else}{message(glossary[term].term)}{/if}
    </a>
  {/if}{#if visible}<span class="definition" role="tooltip" id={tooltipId} bind:this={tooltip}>
      {definitionText}
    </span>{/if}
</span>

<style>
  .term-wrap {
    display: inline;
  }
  .term-link {
    color: var(--c-primary);
    text-decoration: underline dotted;
    text-underline-offset: 0.18em;
    cursor: help;
  }
  button.term-link {
    display: inline;
    padding: 0;
    border: 0;
    background: none;
    color: var(--c-primary);
    font: inherit;
    line-height: inherit;
    text-align: inherit;
    cursor: help;
  }
  @media (max-width: 800px), (pointer: coarse) {
    button.term-link {
      display: inline-flex;
      align-items: center;
      min-block-size: var(--touch-target);
      padding-inline: 2px;
      vertical-align: baseline;
    }
  }
  .term-link:is(:hover, :focus-visible),
  button.term-link[aria-expanded="true"] {
    color: var(--c-primary-hover);
    text-decoration-style: solid;
  }
  .definition {
    position: fixed;
    z-index: 20;
    width: max-content;
    max-width: min(38ch, calc(100vw - 16px));
    max-block-size: calc(100vh - 16px);
    overflow-y: auto;
    overscroll-behavior: contain;
    box-sizing: border-box;
    padding: 8px 11px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    font-size: 13px;
    font-weight: normal;
    line-height: 1.45;
    white-space: normal;
  }
</style>
