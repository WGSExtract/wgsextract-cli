<script lang="ts">
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";

  let {
    dialog = $bindable(),
    name,
    changed = false,
    confirm,
  }: {
    dialog?: HTMLDialogElement;
    name: string;
    /** The server refused an approval because the list changed since it was shown. */
    changed?: boolean;
    confirm: () => void;
  } = $props();

  function proceed() {
    dialog?.close();
    confirm();
  }
</script>

<dialog class="job-dialog" aria-label={text.onlineOnlyDownloadTitle} bind:this={dialog}>
  <h3>{text.onlineOnlyDownloadTitle}</h3>
  {#if changed}<p>{message("next.shell.onlineOnlyChanged")}</p>{/if}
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
