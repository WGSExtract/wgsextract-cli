<script lang="ts">
  import type { Snippet } from "svelte";
  import { ChevronDown, Ellipsis, type LucideIcon } from "@lucide/svelte";

  let {
    label,
    icon: Icon,
    disabled = false,
    iconOnly = false,
    trigger = $bindable(),
    children,
  }: {
    label: string;
    icon?: LucideIcon;
    disabled?: boolean;
    iconOnly?: boolean;
    trigger?: HTMLElement;
    children: Snippet<[() => void]>;
  } = $props();
  const id = $props.id();
  let details = $state<HTMLDetailsElement>();
  let open = $state(false);
  let menu = $state<HTMLDivElement>();
  const focusableItems = '[role="menuitem"]:not(:disabled), [role="menuitemradio"]:not(:disabled)';
  let position = $state({ left: 8, top: 8 });

  function reposition() {
    if (!menu?.matches(":popover-open") || !trigger) return;
    const anchor = trigger.getBoundingClientRect();
    const bounds = menu.getBoundingClientRect();
    const margin = 8;
    const below = anchor.bottom + 4;
    const top = below + bounds.height <= window.innerHeight - margin ? below : anchor.top - bounds.height - 4;
    position = {
      left: Math.max(margin, Math.min(anchor.right - bounds.width, window.innerWidth - bounds.width - margin)),
      top: Math.max(margin, Math.min(top, window.innerHeight - bounds.height - margin)),
    };
  }

  $effect(() => {
    if (!open) return;
    const observer = new ResizeObserver(reposition);
    if (menu) observer.observe(menu);
    window.addEventListener("scroll", reposition, true);
    window.addEventListener("resize", reposition);
    return () => {
      observer.disconnect();
      window.removeEventListener("scroll", reposition, true);
      window.removeEventListener("resize", reposition);
    };
  });

  function close() {
    if (details) details.open = false;
    if (menu?.matches(":popover-open")) menu.hidePopover();
    trigger?.focus();
  }

  function dismiss(event: PointerEvent | KeyboardEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (document.activeElement instanceof Element && document.activeElement.closest("dialog[open]")) return;
      if (!(document.activeElement instanceof Node) || !details.contains(document.activeElement)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      } else if (event.key === "Tab") {
        // Return to the trigger before the browser moves to the next tab stop.
        close();
      } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        const items = Array.from(details.querySelectorAll<HTMLElement>(focusableItems));
        if (!items.length) return;
        event.preventDefault();
        const current = items.indexOf(document.activeElement as HTMLElement);
        const index =
          event.key === "Home"
            ? 0
            : event.key === "End"
              ? items.length - 1
              : current < 0
                ? event.key === "ArrowUp"
                  ? items.length - 1
                  : 0
                : (current + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
        items[index]?.focus();
      }
    } else if (event.target instanceof Node && !details.contains(event.target)) details.open = false;
  }

  function toggle() {
    open = details?.open ?? false;
    if (open && menu) {
      if (!menu.matches(":popover-open")) menu.showPopover();
      reposition();
      menu.querySelector<HTMLElement>(focusableItems)?.focus();
    } else if (menu?.matches(":popover-open")) menu.hidePopover();
  }
</script>

<svelte:window onpointerdown={dismiss} onkeydown={dismiss} />

<!-- Reuse the file-action dropdown layout and theme tokens. -->
<details class="file-overflow action-menu" class:icon-only={iconOnly} bind:this={details} ontoggle={toggle}>
  <!-- Chromium needs an explicit role to expose this icon-bearing summary as a button. -->
  <!-- svelte-ignore a11y_no_redundant_roles -->
  <summary
    bind:this={trigger}
    title={label}
    class:ui-button={!Icon}
    role="button"
    data-kind="quiet"
    data-size="small"
    aria-label={label}
    aria-haspopup="menu"
    aria-expanded={open}
    aria-controls={id}
    aria-disabled={disabled}
    onclick={(event) => {
      if (disabled) event.preventDefault();
    }}
    onkeydown={(event) => {
      if (event.key === " " || event.key === "Enter" || event.key === "ArrowDown") {
        event.preventDefault();
        if (!disabled && details) details.open = event.key === "ArrowDown" || !details.open;
      }
    }}
  >
    {#if Icon}<Icon size={18} aria-hidden="true" />{:else if iconOnly}<Ellipsis
        size={16}
        aria-hidden="true"
      />{:else}{label}<ChevronDown size={16} aria-hidden="true" />{/if}
  </summary>
  <div
    class="file-overflow-menu"
    bind:this={menu}
    popover="manual"
    role="menu"
    aria-label={label}
    {id}
    style:left={`${position.left}px`}
    style:top={`${position.top}px`}
  >
    {@render children(close)}
  </div>
</details>

<style>
  .action-menu > summary.ui-button {
    display: inline-flex;
    inline-size: auto;
    gap: var(--sp-1);
    white-space: nowrap;
  }
  .action-menu > summary:not(.ui-button) {
    border-radius: var(--r-pill);
  }
  .action-menu > summary[aria-disabled="true"],
  .action-menu :global([role="menuitem"]:disabled) {
    opacity: 0.5;
    cursor: default;
  }
  .action-menu :global(a[role="menuitem"]) {
    display: flex;
    align-items: center;
  }
  .action-menu > .file-overflow-menu {
    min-inline-size: min(12rem, calc(100vw - 32px));
    position: fixed;
    inset: auto;
    margin: 0;
    max-inline-size: min(17rem, calc(100vw - 16px));
    max-block-size: calc(100vh - 16px);
    overflow: auto;
  }
  .action-menu > .file-overflow-menu:not(:popover-open) {
    display: none;
  }
</style>
