<script lang="ts">
  import { ChevronLeft, Menu } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import Search from "./Search.svelte";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import Status from "./Status.svelte";

  let {
    back,
    people,
    unassigned,
    canAdd,
    ready,
    disconnected,
    remote,
    onClose,
    closeButton = $bindable(),
    parentLink = $bindable(),
    showMenu,
    menuOpen,
  }: {
    back?: { label: string; href: string };
    people: Person[];
    unassigned: GenomeFile[];
    canAdd: boolean;
    ready: boolean;
    disconnected: boolean;
    remote: boolean;
    onClose?: () => void;
    closeButton?: HTMLButtonElement;
    parentLink?: HTMLAnchorElement;
    showMenu?: () => void;
    menuOpen?: boolean;
  } = $props();

  let wasDisconnected = $state(false);
  $effect(() => {
    if (disconnected) wasDisconnected = true;
  });
  const showStatus = $derived(disconnected || remote);
</script>

<header class="top" role="banner">
  {#if showMenu}
    <button
      class="menu-trigger"
      type="button"
      aria-label={message("next.shell.menu")}
      aria-controls="navigation-drawer"
      aria-expanded={menuOpen}
      aria-haspopup="dialog"
      onclick={(event) => {
        event.currentTarget.focus();
        showMenu();
      }}
    >
      <Menu size={18} aria-hidden="true" />
    </button>
  {/if}
  {#if back}
    {#if onClose}
      <button class="top-back" type="button" bind:this={closeButton} onclick={onClose}>
        <ChevronLeft size={16} aria-hidden="true" /><span>{back.label}</span>
      </button>
    {:else}
      <a class="top-back" href={back.href} bind:this={parentLink}>
        <ChevronLeft size={16} aria-hidden="true" /><span>{back.label}</span>
      </a>
    {/if}
  {/if}
  <div class="top-spacer"></div>
  <Search {people} {unassigned} {canAdd} />
  <span
    class="computer-status"
    class:visually-hidden={!showStatus}
    data-disconnected={disconnected || undefined}
    role="status"
    title={disconnected
      ? text.connectionUnavailable
      : remote
        ? ready
          ? text.connected
          : text.connectionUnavailable
        : undefined}
  >
    {#if disconnected}
      <Status tone="needs_fix"><span class="computer-label">{text.disconnected}</span></Status>
    {:else if remote}
      <Status tone={ready ? "ready" : "neutral"}><span class="computer-label">{text.remote}</span></Status>
    {:else if wasDisconnected && ready}
      {text.connected}
    {/if}
  </span>
</header>
