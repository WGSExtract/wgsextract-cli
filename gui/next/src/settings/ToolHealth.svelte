<script lang="ts">
  import { message } from "../locale.ts";
  import type { Tool } from "./api.ts";
  import { settingsText as t } from "./strings.ts";

  let { tools }: { tools: Tool[] } = $props();
  const required = $derived(tools.filter(({ group, status }) => group === "mandatory" && status !== "unavailable"));
  const blockers = $derived(required.filter(({ status }) => status !== "installed"));
  const optional = $derived(tools.filter(({ group }) => group === "optional"));
  const optionalFound = $derived(optional.filter(({ status }) => status === "installed").length);
</script>

<div class="tool-health" role="status">
  <p>
    <strong>{t.toolsFound(required.length - blockers.length, required.length)}</strong>
  </p>
  {#if blockers.length}
    <p>{t.toolsUnavailable(blockers.map(({ name }) => name).join(", "))}</p>
  {/if}
  {#if optional.length}
    <p class="optional">{message("next.settings.optionalFound", { found: optionalFound, total: optional.length })}</p>
  {/if}
</div>

<style>
  p {
    margin: 0;
    font-size: var(--fs-sm);
  }
  .optional {
    color: var(--c-text-2);
  }
</style>
