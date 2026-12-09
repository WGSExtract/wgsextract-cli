<script lang="ts">
  import { text } from "../strings.ts";

  let {
    dialog = $bindable(),
    name,
    confirm,
  }: {
    dialog?: HTMLDialogElement;
    name: string;
    confirm: () => void;
  } = $props();

  function proceed() {
    dialog?.close();
    confirm();
  }
</script>

<dialog class="job-dialog" aria-label={text.onlineOnlyDownloadTitle} bind:this={dialog}>
  <h3>{text.onlineOnlyDownloadTitle}</h3>
  <p>{text.onlineOnlyDownloadBody(name)}</p>
  <div class="actions">
    <button class="ui-button" type="button" onclick={() => dialog?.close()}>{text.cancel}</button>
    <button class="ui-button" type="button" data-kind="primary" onclick={proceed}>{text.downloadAndContinue}</button>
  </div>
</dialog>

<style>
  dialog h3 {
    margin: 0;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
</style>
