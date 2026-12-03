<script lang="ts">
  import { onMount } from "svelte";
  import type { DownloadConsent } from "./consent.ts";
  import { jobsText as text } from "./text.ts";

  let { consent, dismiss, accept }: { consent: DownloadConsent; dismiss: () => void; accept: (approval: string) => void } = $props();
  let dialog: HTMLDialogElement;
  let cancel: HTMLButtonElement;
  onMount(() => {
    dialog.showModal();
    cancel.focus();
  });
</script>

<dialog class="job-dialog download-consent" aria-labelledby="job-download-title" aria-describedby="job-download-copy"
  bind:this={dialog} onclose={dismiss}>
  <h2 id="job-download-title">{text.downloadTitle}</h2>
  <p id="job-download-copy">{text.downloadDisclosure}</p>
  <dl>
    <dt>{text.downloadHosts}</dt>
    {#each consent.origins as origin (origin)}<dd>{origin}</dd>{/each}
    <dt>{text.downloadFolders}</dt>
    {#each consent.folders as folder (folder)}<dd>{folder}</dd>{/each}
  </dl>
  <details>
    <summary>{text.downloadFiles(consent.files.length)}</summary>
    <ul>{#each consent.files as file (file)}<li>{file}</li>{/each}</ul>
  </details>
  {#if consent.mode === "blocked"}<p>{text.downloadBlocked}</p>
  {:else if consent.mode === "low"}<p>{text.downloadLow}</p>{/if}
  <div class="job-row job-dialog-actions">
    <button class="job-button" type="button" bind:this={cancel} onclick={() => dialog.close()}>{text.cancel}</button>
    {#if consent.mode === "blocked"}
      <a class="job-button" href="#settings">{text.openSettings}</a>
    {:else if consent.approval}
      {@const approval = consent.approval}
      <button class="job-button" type="button" onclick={() => accept(approval)}>{text.allowDownload}</button>
    {/if}
  </div>
</dialog>

<style>
  .download-consent { overflow-wrap: anywhere; }
  dt { font-weight: 600; }
  dd { margin-inline-start: 0; }
  dd + dt { margin-block-start: .65rem; }
</style>
