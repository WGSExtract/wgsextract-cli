<script lang="ts">
  import { message } from "../locale.ts";
  import { recoveryLocation, visiblePath } from "./verification.ts";
  import { verificationText as copy } from "./verification-copy.ts";

  let { source, confirm }: { source: string; confirm: () => void } = $props();
  const heading = $props.id();
  let dialog: HTMLDialogElement;
</script>

<button type="button" class="guided-button" onclick={() => dialog.showModal()}>{copy.move}</button>
<dialog bind:this={dialog} aria-labelledby={heading}>
  <h2 id={heading}>{copy.move}?</h2>
  <dl>
    <dt>{message("next.ui.guided.confirmSourceMove.move-this-original")}</dt>
    <dd><code><bdi>{visiblePath(source)}</bdi></code></dd>
    <dt>{message("next.ui.guided.confirmSourceMove.to-a-folder-beside-it")}</dt>
    <dd><code><bdi>{visiblePath(recoveryLocation(source).pattern)}</bdi></code></dd>
  </dl>
  <p>{copy.suffix}</p>
  <p>{copy.confirmation}</p>
  <p>{copy.restore}</p>
  <form method="dialog">
    <!-- svelte-ignore a11y_autofocus (focus the safe action when the modal opens) -->
    <button class="guided-button" autofocus>{message("next.ui.guided.confirmSourceMove.cancel")}</button>
    <button
      type="button"
      class="guided-button confirm"
      onclick={() => {
        dialog.close();
        confirm();
      }}
    >
      {message("next.ui.guided.confirmSourceMove.move-original")}
    </button>
  </form>
</dialog>

<style>
  dialog {
    background: var(--c-surface);
    color: var(--c-text);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    width: min(34rem, calc(100% - 2rem));
    max-height: calc(100% - 2rem);
    padding: 18px;
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 55%);
  }
  dialog p {
    font-size: 13px;
  }
  dl {
    margin: 12px 0;
  }
  dt {
    font-weight: 650;
  }
  dd {
    margin: 3px 0 10px;
  }
  code {
    white-space: break-spaces;
    overflow-wrap: anywhere;
  }
  p {
    margin: 8px 0;
  }
  dialog form {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 8px;
  }
  .confirm {
    border-color: var(--c-warn-border);
    color: var(--c-warn);
  }
  .confirm:hover {
    background: var(--c-warn-soft);
  }
</style>
