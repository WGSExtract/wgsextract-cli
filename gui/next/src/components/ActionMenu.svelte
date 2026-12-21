<script lang="ts">
  import type { Snippet } from "svelte";
  import type { LucideIcon } from "@lucide/svelte";

  let {
    label,
    icon: Icon,
    disabled = false,
    trigger = $bindable(),
    children,
  }: {
    label: string;
    icon: LucideIcon;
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
<details class="file-overflow action-menu" bind:this={details} ontoggle={toggle}>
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
    <Icon size={18} aria-hidden="true" />
  </summary>
  <div class="file-overflow-menu" role="menu" aria-label={label} {id}>
    {@render children(close)}
  </div>
</details>

<style>
  .action-menu > summary {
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
    max-inline-size: min(17rem, calc(100vw - 32px));
  }
</style>
