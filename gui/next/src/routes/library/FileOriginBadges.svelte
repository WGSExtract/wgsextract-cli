<script lang="ts">
  import type { GenomeFile } from "../../library.ts";
  import { metaText } from "./metadata-text.ts";
  import { isGeneratedFile } from "./model.ts";

  let { file, primary = Boolean(file.primary) }: { file: GenomeFile; primary?: boolean } = $props();
  const generated = $derived(isGeneratedFile(file));
</script>

{#if primary}
  <span class="file-badge file-badge-primary">{metaText.primaryBadge}</span>
{/if}
{#if file.origin !== undefined || generated}
  <span class="file-badge" class:file-badge-lab={!generated}>
    {generated ? metaText.originGenerated : metaText.originLab}
  </span>
{/if}

<style>
  .file-badge {
    display: inline-flex;
    align-items: center;
    flex: none;
    min-block-size: 20px;
    padding: 0 7px;
    border-radius: var(--r-pill);
    border: 1px solid var(--c-border);
    color: var(--c-text-2);
    background: var(--c-surface-2);
    font-size: var(--fs-2xs);
    font-weight: 550;
    line-height: 1;
    white-space: nowrap;
  }
  .file-badge-primary {
    color: var(--c-primary-soft-text);
    border-color: color-mix(in srgb, var(--c-primary) 32%, var(--c-border));
    background: var(--c-primary-soft);
  }
  .file-badge-lab {
    color: var(--c-success);
    border-color: color-mix(in srgb, var(--c-success) 38%, var(--c-border));
    background: color-mix(in srgb, var(--c-success) 9%, var(--c-surface));
  }
</style>
