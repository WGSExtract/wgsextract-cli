<script lang="ts">
  import { ChevronLeft } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import Search from "./Search.svelte";
  import { text } from "../strings.ts";
  import Status from "./Status.svelte";

  let { back, people, unassigned, canAdd, host, ready, onClose, closeButton = $bindable() }: {
    back?: { label: string; href: string }; people: Person[]; unassigned: GenomeFile[];
    canAdd: boolean; host: string; ready: boolean; onClose?: () => void; closeButton?: HTMLButtonElement;
  } = $props();
</script>

<header class="top">
  {#if back}
    {#if onClose}
      <button class="top-back" type="button" bind:this={closeButton} onclick={onClose}>
        <ChevronLeft size={14} aria-hidden="true" /><span>{back.label}</span>
      </button>
    {:else}
      <a class="top-back" href={back.href}><ChevronLeft size={14} aria-hidden="true" /><span>{back.label}</span></a>
    {/if}
  {/if}
  <div class="top-spacer"></div>
  <Search {people} {unassigned} {canAdd} />
  <span class="computer-status" title={ready ? text.connectedTo(host) : text.connectionUnavailable(host)}>
    <Status tone={ready ? "ready" : "neutral"}><span class="host-name">{host}</span></Status>
  </span>
</header>
