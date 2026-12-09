<script lang="ts">
  import type { GenomeFile } from "../../library.ts";
  import { metaText } from "./metadata-text.ts";
  import { isGeneratedFile } from "./model.ts";

  let { file, primary = Boolean(file.primary) }: { file: GenomeFile; primary?: boolean } = $props();
  const generated = $derived(isGeneratedFile(file));
</script>

{#if primary}
  <span class="tag tag-primary">{metaText.primaryBadge}</span>
{/if}
{#if file.origin !== undefined || generated}
  <span class="origin-tag" class:origin-lab={!generated}>
    {generated ? metaText.originGenerated : metaText.originLab}
  </span>
{/if}

<style>
  .tag-primary {
    color: var(--c-primary);
    border-color: color-mix(in srgb, var(--c-primary) 45%, var(--c-border));
    background: color-mix(in srgb, var(--c-primary) 10%, var(--c-surface));
  }
  .origin-tag {
    flex: none;
    font-size: 0.7rem;
    padding: 0.08rem 0.45rem;
    border-radius: 999px;
    border: 1px solid var(--c-border);
    color: var(--c-text-2);
    background: var(--c-surface-2);
    white-space: nowrap;
  }
  .origin-tag.origin-lab {
    border-color: var(--c-ok, #2d8a56);
    color: var(--c-ok, #2d8a56);
    background: transparent;
  }
</style>
