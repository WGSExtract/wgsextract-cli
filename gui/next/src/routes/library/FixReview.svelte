<script lang="ts">
  import { onMount } from "svelte";
  import AddIndex from "../../AddIndex.svelte";
  import { bytes } from "../../jobs/format.ts";
  import type { GenomeFile } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { fileIssue, needsReferenceDownload, referenceHref, referenceIssue } from "./model.ts";

  let { files, canEdit, close, submitted }: {
    files: GenomeFile[]; canEdit: boolean; close: () => void; submitted: (id: string) => void;
  } = $props();
  let dialog: HTMLDialogElement;
  onMount(() => dialog.showModal());
</script>

<dialog class="library-dialog" bind:this={dialog} aria-labelledby="fix-title" onclose={close}>
  <header><h2 id="fix-title">{text.reviewFix}</h2></header>
  <div class="library-dialog-body">
    <ul class="fix-list">
      {#each files as file (file.id)}
        <li>
          <strong class="filename">{file.name}</strong>
          <p>{fileIssue(file)}</p>
          {#if referenceIssue(file) && file.ref}
            <p>{text.referenceNeeded(file.ref)} {text.referenceAvailability}</p>
            {#if needsReferenceDownload(file)}
              <p>{file.readiness?.reference_download_bytes ? text.downloadSize(bytes(file.readiness.reference_download_bytes)) : text.downloadSizeUnknown}</p>
            {/if}
            <a class="quiet next-action" href={referenceHref(file.ref)} onclick={() => dialog.close()}>{text.references}</a>
          {/if}
          {#if canEdit && file.readiness?.index === "missing"}
            <AddIndex {file} onSubmitted={submitted} />
          {/if}
        </li>
      {/each}
    </ul>
  </div>
  <footer><button class="quiet" type="button" onclick={() => dialog.close()}>{text.close}</button></footer>
</dialog>

<style>
  .fix-list { list-style: none; margin: 0; padding: 0; }
  li + li { border-top: 1px solid var(--c-border); padding-top: 12px; margin-top: 12px; }
  p { margin: 4px 0 8px; }
</style>
