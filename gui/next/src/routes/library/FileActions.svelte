<script lang="ts">
  import { Ellipsis } from "@lucide/svelte";
  import type { GenomeFile } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { assignHref, fileIssue, sourceFolder } from "./model.ts";

  let {
    files,
    label,
    assign = false,
    review,
    unlist,
  }: {
    files: GenomeFile[];
    label: string;
    assign?: boolean;
    review: (files: GenomeFile[]) => void;
    unlist: (file: GenomeFile) => void;
  } = $props();
  const fixes = $derived(files.filter(fileIssue));
  let details: HTMLDetailsElement;

  function act(callback: () => void) {
    details.open = false;
    details.querySelector("summary")?.focus();
    callback();
  }
</script>

<details class="file-overflow" bind:this={details}>
  <summary aria-label={text.fileActions(label)}><Ellipsis size={15} aria-hidden="true" /></summary>
  {#if fixes.length}<button type="button" class="quiet" onclick={() => act(() => review(fixes))}>
      {text.reviewFix}
    </button>{/if}
  {#if assign && files[0]?.selection}<a href={assignHref(files[0].id)} class="quiet">{text.choosePerson}</a>{/if}
  {#each files as file (file.id)}
    <button
      type="button"
      class="quiet"
      aria-label={text.unlistNamed(file.name, sourceFolder(file))}
      onclick={() => act(() => unlist(file))}
    >
      {files.length > 1 ? text.unlistNamed(file.name) : text.unlistFileFlow}
    </button>
  {/each}
</details>
