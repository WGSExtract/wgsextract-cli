<script lang="ts">
  import { message } from "../../locale.ts";
  import type { Snippet } from "svelte";
  import glossary from "./content/glossary.json";
  import { learnHref } from "./routes.ts";

  let { term, children }: { term: keyof typeof glossary; children?: Snippet } = $props();
  const instanceId = $props.id();
  const tooltipId = `${instanceId}-definition`;
  let link: HTMLAnchorElement;
  let tooltip: HTMLSpanElement;
  let hovered = $state(false);
  let focused = $state(false);
  let dismissed = $state(false);
  const visible = $derived((hovered || focused) && !dismissed);

  function position() {
    const rect = link.getBoundingClientRect();
    const { offsetWidth, offsetHeight } = tooltip;
    const left = Math.max(8, Math.min(rect.left, document.documentElement.clientWidth - offsetWidth - 8));
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const availableBottom = window.innerHeight - barHeight - 8;
    const top = rect.bottom + offsetHeight < availableBottom ? rect.bottom : rect.top - offsetHeight;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${Math.max(8, top)}px`;
  }

  $effect(() => {
    if (!visible) return;
    position();
    function dismiss(event: KeyboardEvent) {
      if (event.key === "Escape") dismissed = true;
    }
    window.addEventListener("keydown", dismiss);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      window.removeEventListener("keydown", dismiss);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  });
</script>

<span
  role="presentation"
  onpointerenter={(event) => {
    if (event.pointerType === "touch") return;
    hovered = true;
    dismissed = false;
  }}
  onpointerleave={() => {
    hovered = false;
  }}
>
  <a
    class="term-link"
    href={learnHref("glossary", term)}
    aria-describedby={tooltipId}
    bind:this={link}
    onfocus={() => {
      focused = true;
      dismissed = false;
    }}
    onblur={() => {
      focused = false;
    }}
  >
    {#if children}{@render children()}{:else}{message(glossary[term].term)}{/if}
  </a><span class="definition" role="tooltip" id={tooltipId} bind:this={tooltip} hidden={!visible}>
    {message(glossary[term].short)}
  </span>
</span>

<style>
  .term-link {
    text-decoration: underline dotted;
    text-underline-offset: 0.18em;
  }
  .term-link:is(:hover, :focus-visible) {
    color: var(--c-primary-hover);
    text-decoration-style: solid;
  }
  .definition {
    position: fixed;
    z-index: 20;
    width: max-content;
    max-width: min(30ch, calc(100vw - 16px));
    box-sizing: border-box;
    padding: 6px 10px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: 0 3px 12px rgb(0 0 0 / 14%);
    font-size: 13px;
    font-weight: normal;
    line-height: 1.4;
    white-space: normal;
  }
</style>
