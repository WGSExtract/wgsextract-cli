<script lang="ts">
  import { X } from "@lucide/svelte";
  import type { Snippet } from "svelte";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";

  let { open = $bindable(false), children }: { open: boolean; children: Snippet } = $props();
  let drawer: HTMLDialogElement;

  $effect(() => {
    if (open && !drawer.open) drawer.showModal();
    if (!open && drawer.open) drawer.close();
  });

  function dismiss(event: MouseEvent) {
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    if (
      event.target === drawer ||
      (event.target instanceof Element && event.target.closest("nav a, nav button[aria-haspopup='dialog']"))
    )
      drawer.close();
  }

  function trapFocus(event: KeyboardEvent) {
    if (event.key !== "Tab") return;
    const items = [...drawer.querySelectorAll<HTMLElement>("a[href], button:not(:disabled)")];
    const first = items[0];
    const last = items.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  }
</script>

<dialog
  id="navigation-drawer"
  class="navigation-drawer"
  aria-label={message("next.shell.menu")}
  bind:this={drawer}
  onclick={dismiss}
  onkeydown={trapFocus}
  onclose={() => (open = false)}
>
  <div class="drawer-heading">
    <!-- svelte-ignore a11y_autofocus (Focus the close control when the user opens the drawer.) -->
    <button type="button" class="drawer-close" aria-label={text.close} onclick={() => drawer.close()} autofocus>
      <X size={18} aria-hidden="true" />
    </button>
  </div>
  {@render children()}
</dialog>
