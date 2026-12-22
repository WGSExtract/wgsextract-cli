<script lang="ts">
  import WgseIcon from "../icons/WgseIcon.svelte";
  import type { TaskIconDefinition } from "./icons.ts";

  let { icon }: { icon: TaskIconDefinition } = $props();
</script>

{#if typeof icon === "string"}
  <WgseIcon name={icon} size={16} aria-hidden="true" />
{:else}
  {@const Lucide = icon}
  <Lucide size={16} aria-hidden="true" />
{/if}
