<script lang="ts">
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import type { UseTypeRestrictionInfo } from "../use-type.ts";
  import type { Tool } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  import { downloadSource } from "./tool-inventory.ts";

  let {
    tool,
    action,
    canDownload,
    restriction,
    busy,
    focused = false,
    close,
    members,
    working = false,
    cancel,
    run,
  }: {
    tool: Tool;
    action: "install" | "remove";
    canDownload: boolean;
    restriction?: UseTypeRestrictionInfo;
    busy: boolean;
    focused?: boolean;
    members?: string[];
    working?: boolean;
    close: () => void;
    cancel: () => void;
    run: () => void;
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
  const source = $derived(downloadSource(tool));
</script>

<div class="tool-disclosure">
  {#if install}
    {#if source}<p>{t.toolDownload(source.what, source.from)}</p>{/if}
    {#if tool.downloadSize}<p>{tool.downloadSize}</p>{/if}
    {#if licensed}
      {#if tool.license}
        <p><strong>{tool.license.name}</strong>: {tool.license.terms}</p>
        <p>{t.readToolLicense} <code>{tool.license.url}</code></p>
      {:else}
        <p>{t.toolLicenseUnavailable}</p>
      {/if}
    {/if}
    {#if restriction}
      <UseTypeNotice restrictions={[restriction]} compact />
    {/if}
    {#if !canDownload}
      <p>{t.installOffline}</p>
      <a class="ui-button" data-size="small" href="/next/settings/network">{t.networkSettings}</a>
    {/if}
  {:else}
    {#if members}<p>{t.removeEnvironmentTools((tool.environmentTools ?? members).join(", "))}</p>
    {:else}<p>{t.removeIncludes((tool.environmentTools ?? [tool.name]).join(", "))}</p>{/if}
  {/if}
  {#if working}<p>{t.installRunning}</p>{/if}
  <div class="utility-actions">
    {#if !working}
      <button
        class="ui-button"
        data-size="small"
        type="button"
        disabled={busy ||
          (install && (!canDownload || !source || Boolean(restriction) || (!!licensed && !tool.license)))}
        onclick={run}
      >
        {install
          ? licensed
            ? t.acceptInstall
            : t.confirmInstall
          : tool.environment === "jartools"
            ? label
            : t.confirmRemove}
      </button>
    {/if}
    <button class="ui-button" data-size="small" data-kind="quiet" type="button" onclick={working ? cancel : close}>
      {t.cancel}
    </button>
  </div>
</div>

<style>
  p {
    margin: 4px 0;
    overflow-wrap: anywhere;
  }
  .tool-disclosure {
    margin: 0;
    padding: var(--sp-3) var(--sp-4);
    border: 0;
    background: var(--c-surface-2);
    text-align: start;
  }
</style>
