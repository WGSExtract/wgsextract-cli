<script lang="ts">
  import { onMount } from "svelte";
  import { message } from "../locale.ts";
  import { referenceSize, referenceText as t } from "../references/strings.ts";
  import type { DownloadConsent } from "./consent.ts";
  import { jobsText as text } from "./text.ts";

  let {
    consent,
    dismiss,
    accept,
    analysis = false,
    title: titleProp,
    acceptLabel: acceptLabelProp,
    note,
    busy = false,
  }: {
    consent: DownloadConsent;
    dismiss: () => void;
    accept: (approval: string) => void;
    analysis?: boolean;
    title?: string;
    acceptLabel?: string;
    note?: string;
    busy?: boolean;
  } = $props();
  const title = $derived(titleProp ?? (analysis ? message("next.jobs.reviewDownloadRetry") : text.downloadTitle));
  const acceptLabel = $derived(
    acceptLabelProp ?? (analysis ? message("next.jobs.allowAnalysisDownload") : text.allowDownload)
  );
  let dialog: HTMLDialogElement;
  let cancel: HTMLButtonElement;
  onMount(() => {
    dialog.showModal();
    cancel.focus();
  });
</script>

<dialog
  class="job-dialog download-consent"
  aria-labelledby="job-download-title"
  aria-describedby="job-download-copy"
  bind:this={dialog}
  onclose={dismiss}
  oncancel={(event) => {
    if (busy) event.preventDefault();
  }}
>
  <h2 id="job-download-title">{title}</h2>
  <p id="job-download-copy">{analysis ? message("next.jobs.analysisDownloadDisclosure") : text.downloadDisclosure}</p>
  <dl>
    <dt>{text.downloadHosts}</dt>
    {#each consent.origins as origin (origin)}<dd>{origin}</dd>{/each}
    <dt>{text.downloadFolders}</dt>
    {#each consent.folders as folder (folder)}<dd>{folder}</dd>{/each}
    <dt>{t.transferSize}</dt>
    <dd>{consent.downloadBytes ? t.cachedAmount(referenceSize(consent.downloadBytes)) : t.unknownTransferSize}</dd>
    {#if consent.licences?.length}
      <dt>{text.downloadLicence}</dt>
      {#each consent.licences as licence (licence)}<dd>{licence}</dd>{/each}
    {/if}
  </dl>
  <details>
    <summary>{text.downloadFiles(consent.files.length)}</summary>
    <ul>
      {#each consent.files as file (file)}<li>{file}</li>{/each}
    </ul>
  </details>
  {#if note}<p>{note}</p>{/if}
  <p>{t.transferCost}</p>
  {#if consent.mode === "blocked"}<p>{text.downloadBlocked}</p>
  {:else if consent.mode === "low"}<p>{text.downloadLow}</p>{/if}
  <div class="job-row job-dialog-actions">
    <button class="job-button" type="button" bind:this={cancel} disabled={busy} onclick={() => dialog.close()}>
      {text.cancel}
    </button>
    {#if consent.mode === "blocked"}
      <a class="ui-button" href="/next/settings/network">{text.openSettings}</a>
    {:else if consent.approval}
      {@const approval = consent.approval}
      <button class="job-button" type="button" disabled={busy} onclick={() => accept(approval)}>{acceptLabel}</button>
    {/if}
  </div>
</dialog>

<style>
  .download-consent {
    overflow-wrap: anywhere;
  }
  dt {
    font-weight: 600;
  }
  dd {
    margin-inline-start: 0;
  }
  dd + dt {
    margin-block-start: 0.65rem;
  }
</style>
