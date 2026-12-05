<script lang="ts">
  import type { GenomeFile } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { libraryViewerEntry, type OpenViewer } from "../access/viewer.ts";

  let { copy, open, person }: { copy: GenomeFile; open?: OpenViewer; person?: string } = $props();
</script>

{#if open}
  <button
    type="button"
    class="quiet copy-link"
    aria-label={`View ${copy.name}`}
    title={copy.name}
    onclick={(event) => open?.(libraryViewerEntry(copy, person), event.currentTarget)}
  >
    {text.compressedCopy}
  </button>
{:else}
  <span title={copy.name}>{text.compressedCopy}</span>
{/if}

<style>
  .copy-link {
    padding: 0;
    border: 0;
    background: transparent;
    color: var(--c-primary);
    font-size: inherit;
    font-weight: inherit;
    text-align: start;
    text-decoration: underline;
    text-underline-offset: 0.18em;
  }
</style>
