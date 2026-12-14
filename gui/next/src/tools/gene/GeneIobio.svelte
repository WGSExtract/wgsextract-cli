<script lang="ts">
  import { onMount } from "svelte";
  import { geneIobioConsentVersion } from "../../../../app/shared/gene-iobio.js";
  import UseTypeNotice from "../../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import { activeLocale } from "../../locale.ts";
  import { disallowedUse } from "../../use-type.ts";
  import { geneRequest, type GeneText } from "./gene.ts";

  let {
    gene,
    build,
    displayBuild,
    files,
    t,
    onClose,
  }: {
    gene: string;
    build: string;
    displayBuild: string;
    files: string[];
    t: GeneText;
    onClose: () => void;
  } = $props();
  const { useType } = desktopLocation();
  const restriction = $derived(disallowedUse("gene_iobio", useType(), activeLocale()));
  let dialog: HTMLDialogElement;
  let cancel: HTMLButtonElement;
  let allow: HTMLButtonElement;
  let busy = $state(false);
  let failed = $state(false);

  onMount(() => {
    dialog.showModal();
    cancel.focus();
  });

  async function confirm() {
    if (busy || restriction) return;
    busy = true;
    failed = false;
    try {
      await geneRequest("gene/iobio/open", { gene, build, consentVersion: geneIobioConsentVersion });
      dialog.close();
    } catch {
      busy = false;
      failed = true;
      requestAnimationFrame(() => allow?.focus());
    }
  }
</script>

<dialog
  bind:this={dialog}
  class="sheet gene-consent"
  aria-labelledby="iobio-title"
  aria-describedby="iobio-licence iobio-privacy"
  aria-busy={busy}
  onclose={onClose}
  oncancel={(event) => {
    if (busy) event.preventDefault();
  }}
>
  <h3 id="iobio-title">{t("iobio.title")}</h3>
  <p id="iobio-licence">{t("iobio.licence")}</p>
  <p id="iobio-privacy">{t("iobio.privacy", { gene, build: displayBuild })}</p>
  {#if files.length}
    <p>{t("iobio.loadFiles")}</p>
    <ul>
      {#each files as file (file)}<li>
          <bdi>{file}</bdi>{#if !/\.(bam|cram|vcf\.gz)$/.test(file)}
            ({t("iobio.unsupportedFile")}){/if}
        </li>{/each}
    </ul>
  {/if}
  {#if restriction}<UseTypeNotice restrictions={[restriction]} compact />{/if}
  {#if failed}<p role="alert">{t("iobio.error")}</p>{/if}
  <div class="gene-actions">
    <button class="ui-button" type="button" bind:this={cancel} disabled={busy} onclick={() => dialog.close()}>
      {t("iobio.cancel")}
    </button>
    <button
      class="ui-button"
      data-kind="primary"
      type="button"
      bind:this={allow}
      disabled={busy || Boolean(restriction)}
      onclick={confirm}
    >
      {t("iobio.open")}
    </button>
  </div>
</dialog>
