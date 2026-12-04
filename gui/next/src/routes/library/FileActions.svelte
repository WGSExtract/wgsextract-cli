<script lang="ts">
  import { Ellipsis } from "@lucide/svelte";
  import type { GenomeFile } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { assignHref, fileIssue } from "./model.ts";

  let { file, assign = false, review, unlist }: {
    file: GenomeFile; assign?: boolean; review: (files: GenomeFile[]) => void; unlist: (file: GenomeFile) => void;
  } = $props();
  let details: HTMLDetailsElement;

  function act(callback: () => void) {
    details.open = false;
    details.querySelector("summary")?.focus();
    callback();
  }
</script>

<details class="file-overflow" bind:this={details}>
  <summary aria-label={text.fileActions(file.name)}><Ellipsis size={15} aria-hidden="true" /></summary>
  {#if fileIssue(file)}<button type="button" class="quiet" onclick={() => act(() => review([file]))}>{text.reviewFix}</button>{/if}
  {#if assign && file.selection}<a href={assignHref(file.id)} class="quiet">{text.choosePerson}</a>{/if}
  <button type="button" class="quiet" aria-label={text.unlistNamed(file.name, file.location)}
    onclick={() => act(() => unlist(file))}>{text.unlistFileFlow}</button>
</details>
