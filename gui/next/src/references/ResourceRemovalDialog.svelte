<script lang="ts">
  import type { ResourceRemovalConfirmation } from "./resource-action.ts";
  import type { resourceText } from "./resource-text.ts";

  let {
    confirmation,
    copy,
    onClose,
  }: {
    confirmation?: ResourceRemovalConfirmation;
    copy: ReturnType<typeof resourceText>;
    onClose: () => void;
  } = $props();
  let dialog: HTMLDialogElement;

  $effect(() => {
    if (confirmation && !dialog.open) dialog.showModal();
  });
</script>

<dialog
  class="job-dialog"
  bind:this={dialog}
  aria-label={confirmation ? copy.confirm(confirmation.label) : undefined}
  onclose={onClose}
>
  {#if confirmation}
    {@const target = confirmation}
    <h2>{copy.confirm(target.label)}</h2>
    <p>{copy.impact(target.selection.expected)}</p>
    <div class="job-row job-dialog-actions">
      <button type="button" class="job-button" onclick={() => dialog.close()}>{copy.keep}</button>
      <button
        type="button"
        class="job-button job-danger"
        onclick={() => {
          dialog.close();
          target.run();
        }}
      >
        {copy.remove(target.label)}
      </button>
    </div>
  {/if}
</dialog>

<style>
  dialog {
    text-align: start;
  }
</style>
