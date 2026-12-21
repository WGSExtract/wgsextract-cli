<script lang="ts">
  import type { Tool } from "./api.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    tool,
    action,
    focused = false,
    members,
    open,
    id,
    toggle,
  }: {
    tool: Tool;
    action: "install" | "remove";
    focused?: boolean;
    members?: string[];
    open: boolean;
    id: string;
    toggle: () => void;
  } = $props();
  const install = $derived(action === "install");
  const label = $derived(
    members && !focused
      ? install
        ? t.installEnvironment
        : t.confirmRemove
      : install
        ? t.installTool(tool.name)
        : t.removeTool(tool.name)
  );
  const licensed = $derived(install && tool.licenseAcceptanceRequired);
</script>

<button
  {id}
  type="button"
  class="utility-button tool-action"
  aria-expanded={open}
  aria-controls={`${id}-disclosure`}
  onclick={toggle}
>
  {licensed ? t.reviewToolLicense(tool.name) : label}
</button>

<style>
  .tool-action[aria-expanded="true"] {
    background: var(--c-surface-2);
  }
</style>
