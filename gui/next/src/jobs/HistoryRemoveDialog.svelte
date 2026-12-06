<script lang="ts">
  import type { HistoryRemovalRequest } from "./api.ts";
  import { jobsText as text } from "./text.ts";

  let {
    request,
    dialog = $bindable(),
    keepButton = $bindable(),
    disabled,
    cancel,
    confirm,
  }: {
    request: HistoryRemovalRequest | undefined;
    dialog: HTMLDialogElement | undefined;
    keepButton: HTMLButtonElement | undefined;
    disabled: boolean;
    cancel: () => void;
    confirm: () => void;
  } = $props();
</script>

<dialog
  class="job-dialog"
  aria-labelledby="job-history-remove-title"
  bind:this={dialog}
  oncancel={(event) => {
    event.preventDefault();
    cancel();
  }}
>
  <h2 id="job-history-remove-title">
    {#if request?.mode === "single"}
      {text.removeHistorySingleTitle(request.title ?? "")}
    {:else if request?.mode === "selected"}
      {text.removeHistorySelectedTitle(request.ids.length)}
    {:else if request}
      {text.clearHistoryTitle(request.ids.length)}
    {/if}
  </h2>
  <p>
    {#if request?.mode === "single"}
      {text.removeHistoryCopy}
    {:else if request?.mode === "selected"}
      {text.removeHistoryBulkCopy}
    {:else}
      {text.clearHistoryCopy}
    {/if}
  </p>
  <div class="job-row job-dialog-actions">
    <button class="job-button" type="button" bind:this={keepButton} onclick={cancel}>
      {text.keepHistory}
    </button>
    <button class="job-button job-confirm-stop" type="button" {disabled} onclick={confirm}>
      {request?.mode === "all" ? text.clearFinishedHistory : text.confirmRemoveHistory}
    </button>
  </div>
</dialog>
