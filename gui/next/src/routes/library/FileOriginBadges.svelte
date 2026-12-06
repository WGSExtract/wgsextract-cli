<script lang="ts">
  import type { GenomeFile } from "../../library.ts";
  import { metaText } from "./metadata-text.ts";

  let { file, primary = Boolean(file.primary) }: { file: GenomeFile; primary?: boolean } = $props();
</script>

{#if primary}
  <span class="tag tag-primary">{metaText.primaryBadge}</span>
{/if}
{#if file.origin === "generated"}
  <span class="tag tag-generated">{metaText.originGenerated}</span>
{:else if file.origin === "lab"}
  <span class="tag tag-lab">{metaText.originLab}</span>
{/if}

<style>
  .tag-primary {
    color: var(--c-primary);
    border-color: color-mix(in srgb, var(--c-primary) 45%, var(--c-border));
    background: color-mix(in srgb, var(--c-primary) 10%, var(--c-surface));
  }
  .tag-generated {
    color: var(--c-text-2);
    background: var(--c-surface-2);
  }
  .tag-lab {
    color: var(--c-text-2);
  }
</style>
