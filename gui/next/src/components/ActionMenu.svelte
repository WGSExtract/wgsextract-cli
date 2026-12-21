<script lang="ts">
  import type { Snippet } from "svelte";
  import type { LucideIcon } from "@lucide/svelte";

  let {
    label,
    icon: Icon,
    overlay = false,
    disabled = false,
    trigger = $bindable(),
    children,
  }: {
    label: string;
    icon: LucideIcon;
    overlay?: boolean;
    disabled?: boolean;
    trigger?: HTMLElement;
    children: Snippet<[() => void]>;
  } = $props();
  const id = $props.id();
  let details = $state<HTMLDetailsElement>();
  let open = $state(false);

  function close() {
    if (details) details.open = false;
    trigger?.focus();
  }

  function dismiss(event: PointerEvent | KeyboardEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (!(document.activeElement instanceof Node) || !details.contains(document.activeElement)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close();
      } else if (event.key === "Tab") {
        // Return to the trigger before the browser moves to the next tab stop.
        close();
      } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        const items = Array.from(details.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)'));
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
    if (open) details?.querySelector<HTMLElement>('[role="menuitem"]:not(:disabled)')?.focus();
  }
</script>

<svelte:window onpointerdown={dismiss} onkeydown={dismiss} />

<!-- Reuse the file-action dropdown layout and theme tokens. -->
<details class="file-overflow action-menu" class:overlay bind:this={details} ontoggle={toggle}>
  <!-- Chromium needs an explicit role to expose this icon-bearing summary as a button. -->
  <!-- svelte-ignore a11y_no_redundant_roles -->
  <summary
    bind:this={trigger}
    title={label}
    aria-label={label}
    role="button"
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
    <span><Icon size={16} aria-hidden="true" /></span>
  </summary>
  <div class="file-overflow-menu" role="menu" aria-label={label} {id}>
    {@render children(close)}
  </div>
</details>

<style>
  .action-menu > summary {
    border-radius: var(--r-pill);
  }
  .action-menu > summary span {
    display: grid;
    place-items: center;
  }
  /* Keep the hit area larger than the visible control over the photo. */
  .action-menu.overlay > summary {
    inline-size: var(--touch-target);
    block-size: var(--touch-target);
    border: 0;
    background: transparent;
  }
  .overlay > summary span {
    inline-size: 28px;
    block-size: 28px;
    border: 1px solid var(--c-border);
    border-radius: inherit;
    color: var(--c-text);
    background: var(--c-surface);
    box-shadow: var(--shadow-1);
  }
  .overlay > summary:is(:hover, :focus-visible, [aria-expanded="true"]) span {
    background: var(--c-surface-2);
    border-color: var(--c-border-strong);
  }
  .overlay > summary:focus-visible {
    outline: none;
  }
  .overlay > summary:focus-visible span {
    outline: 2px solid var(--c-focus);
    outline-offset: 3px;
  }
  .action-menu > summary[aria-disabled="true"] {
    opacity: 0.5;
    cursor: default;
  }
  .action-menu > .file-overflow-menu {
    inset-inline-start: 0;
    inset-inline-end: auto;
    max-inline-size: min(17rem, calc(100vw - 32px));
  }
  @container main (max-width: 560px) {
    /* Anchor the menu to the row, not the icon, when it would run off the right edge. */
    .action-menu:not(.overlay) {
      position: static;
    }
    .action-menu:not(.overlay) > .file-overflow-menu {
      inset-inline: auto 0;
      min-inline-size: min(12rem, 100%);
      max-inline-size: min(17rem, 100%);
    }
  }
</style>
