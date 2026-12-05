<script lang="ts">
  import { ChevronLeft } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import Search from "./Search.svelte";
  import { text } from "../strings.ts";
  import Status from "./Status.svelte";

  let {
    back,
    people,
    unassigned,
    canAdd,
    computerLabel,
    ready,
    onClose,
    closeButton = $bindable(),
    parentLink = $bindable(),
  }: {
    back?: { label: string; href: string };
    people: Person[];
    unassigned: GenomeFile[];
    canAdd: boolean;
    computerLabel: string;
    ready: boolean;
    onClose?: () => void;
    closeButton?: HTMLButtonElement;
    parentLink?: HTMLAnchorElement;
  } = $props();
</script>

<header class="top">
  {#if back}
    {#if onClose}
      <button class="top-back" type="button" bind:this={closeButton} onclick={onClose}>
        <ChevronLeft size={14} aria-hidden="true" /><span>{back.label}</span>
      </button>
    {:else}
      <a class="top-back" href={back.href} bind:this={parentLink}>
        <ChevronLeft size={14} aria-hidden="true" /><span>{back.label}</span>
      </a>
    {/if}
  {/if}
  <div class="top-spacer"></div>
  <Search {people} {unassigned} {canAdd} />
  <span class="computer-status" title={ready ? text.connected : text.connectionUnavailable}>
    <Status tone={ready ? "ready" : "neutral"}><span class="computer-label">{computerLabel}</span></Status>
  </span>
</header>
