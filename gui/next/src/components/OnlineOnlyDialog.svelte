<script lang="ts">
  import { formatList, message } from "../locale.ts";
  import { text } from "../strings.ts";

  let {
    dialog = $bindable(),
    name,
    changed = false,
    references = [],
    confirm,
    onClose,
  }: {
    dialog?: HTMLDialogElement;
    name: string;
    /** The server refused an approval because the list changed since it was shown. */
    changed?: boolean;
    /** The folders or manifests that left the job's reference FASTA unconfirmed: continuing approves it too. */
    references?: readonly string[];
    confirm: () => void;
    onClose?: () => void;
  } = $props();

  function proceed() {
    dialog?.close();
    confirm();
  }
</script>

<dialog class="job-dialog" aria-label={text.onlineOnlyDownloadTitle} bind:this={dialog} onclose={() => onClose?.()}>
  <h3>{text.onlineOnlyDownloadTitle}</h3>
  {#if changed}<p>{message("next.shell.onlineOnlyChanged")}</p>{/if}
  <p>{text.onlineOnlyDownloadBody(name)}</p>
  {#if references.length}<p>{text.onlineOnlyUnconfirmedReference(formatList([...references]))}</p>{/if}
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
