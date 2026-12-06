<script lang="ts">
  import { message } from "../locale.ts";
  import type { DesktopSettings } from "./api.ts";

  let {
    settings,
    checked = $bindable(false),
    disabled,
  }: {
    settings: DesktopSettings;
    checked: boolean;
    disabled: boolean;
  } = $props();
</script>

<div class="allow-removals-setting">
  <label class="utility-field" for="desktop-allow-removals">
    <span>
      {message("next.settings.allowRemovals")}
      <small>{message("next.settings.allowRemovalsHelp")}</small>
      {#if settings.remote}
        <small>{message("next.settings.allowRemovalsRemote")}</small>
      {/if}
    </span>
    <input
      class="ui-switch"
      id="desktop-allow-removals"
      type="checkbox"
      bind:checked
      disabled={disabled || settings.remote === true}
    />
  </label>
  {#if settings.removalsRestartRequired}
    <p class="removals-restart-note" role="status">{message("next.settings.restartRemovals")}</p>
  {/if}
</div>

<style>
  .allow-removals-setting .utility-field {
    border-bottom: 0;
  }
  .removals-restart-note {
    margin: 0 0 10px;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
</style>
