<script lang="ts">
  import { ChevronRight } from "@lucide/svelte";
  import { onMount, type Snippet } from "svelte";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import { taskText } from "../tasks/text.ts";

  let {
    open = $bindable(false),
    scrollOnMount = false,
    children,
  }: { open?: boolean; scrollOnMount?: boolean; children: Snippet } = $props();
  let opened = $state(false);
  let disclosure: HTMLDetailsElement;
  onMount(() => {
    if (scrollOnMount) scrollIntoScrollParent(disclosure, { block: "start" });
  });
</script>

<details
  class="task-options"
  bind:open
  bind:this={disclosure}
  ontoggle={() => {
    if (open) opened = true;
  }}
>
  <summary class="sheet"><ChevronRight size={16} aria-hidden="true" />{taskText.allOptions}</summary>
  {#if open || opened}<div class="task-options-body">{@render children()}</div>{/if}
</details>

<style>
  summary {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: var(--sp-2) var(--sp-3);
    min-block-size: var(--touch-target);
    cursor: pointer;
    font-weight: 600;
  }
  details[open] > summary :global(svg) {
    transform: rotate(90deg);
  }
  .task-options-body {
    padding-block-start: var(--sp-3);
    min-width: 0;
  }
</style>
