<script lang="ts">
  import { onMount } from "svelte";
  import { text } from "./strings.ts";
  import { settingsText } from "./settings/strings.ts";
  import type { UpdateResult } from "./settings/updates.ts";
  let {
    version,
    update,
    checkUpdate,
    close,
  }: {
    version?: string;
    update?: UpdateResult;
    checkUpdate?: () => void;
    close: () => void;
  } = $props();
  let dialog: HTMLDialogElement;
  onMount(() => dialog.showModal());
</script>

<dialog bind:this={dialog} class="library-dialog" aria-labelledby="about-title" onclose={close}>
  <header><h2 id="about-title">{text.aboutTitle}</h2></header>
  <div class="library-dialog-body">
    <p>{text.aboutLicense}</p>
    {#if version}<p>{text.aboutVersion(version)}</p>{/if}
    <p>{text.aboutSource}</p>
    {#if update?.availableVersion}
      <p><strong>{settingsText.updateAvailable(update.availableVersion)}</strong></p>
      {#if update.body}<details>
          <summary>{settingsText.updateNotes}</summary>
          <p class="release-notes">{update.body.slice(0, 16_384)}</p>
        </details>{/if}
      {#if checkUpdate}<button type="button" class="ui-button" onclick={checkUpdate}>
          {settingsText.updateCheck}
        </button>{/if}
    {:else if update}
      <p>{settingsText.updateCurrent}</p>
    {/if}
  </div>
  <footer><button type="button" class="primary" onclick={() => dialog.close()}>{text.done}</button></footer>
</dialog>

<style>
  .release-notes {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
