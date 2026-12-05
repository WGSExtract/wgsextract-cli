<script lang="ts">
  import type { Tool } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  import { downloadSource } from "./tool-inventory.ts";

  let {
    tool,
    action,
    canDownload,
    busy,
    focused = false,
    members,
    working = false,
    cancel,
    run,
  }: {
    tool: Tool;
    action: "install" | "remove";
    canDownload: boolean;
    busy: boolean;
    focused?: boolean;
    members?: string[];
    working?: boolean;
    cancel: () => void;
    run: () => void;
  } = $props();
  let disclosure: HTMLDetailsElement;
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

<details bind:this={disclosure} open={focused || undefined} class="tool-action">
  <summary>{licensed ? t.reviewToolLicense(tool.name) : label}</summary>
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
      {#if !canDownload}
        <p>{t.installOffline}</p>
        <a class="ui-button" data-size="small" href="#settings/network">{t.networkSettings}</a>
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
          disabled={busy || (install && (!canDownload || !source || (!!licensed && !tool.license)))}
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
      <button
        class="ui-button"
        data-size="small"
        data-kind="quiet"
        type="button"
        onclick={working ? cancel : () => (disclosure.open = false)}
      >
        {t.cancel}
      </button>
    </div>
  </div>
</details>

<style>
  summary {
    color: var(--c-primary);
    cursor: pointer;
    font-weight: 600;
  }
  summary:hover {
    text-decoration: underline;
  }
  p {
    margin: 4px 0;
    overflow-wrap: anywhere;
  }
  .tool-disclosure {
    padding-block: 4px;
  }
</style>
