<script lang="ts">
  import { onMount } from "svelte";
  import { text } from "./strings.ts";
  let { version, close }: { version?: string; close: () => void } = $props();
  let dialog: HTMLDialogElement;
  onMount(() => dialog.showModal());
</script>

<dialog bind:this={dialog} class="library-dialog" aria-labelledby="about-title" onclose={close}>
  <header><h2 id="about-title">{text.aboutTitle}</h2></header>
  <div class="library-dialog-body">
    <p>{text.aboutLicense}</p>
    {#if version}<p>{text.aboutVersion(version)}</p>{/if}
    <p>{text.aboutSource}</p>
  </div>
  <footer><button type="button" class="primary" onclick={() => dialog.close()}>{text.done}</button></footer>
</dialog>
