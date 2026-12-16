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
  <summary class="utility-button">{licensed ? t.reviewToolLicense(tool.name) : label}</summary>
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
  .tool-action {
    display: inline-block;
    max-inline-size: 100%;
  }
  .tool-action[open] {
    display: block;
    inline-size: 100%;
  }
  .tool-action > summary {
    list-style: none;
  }
  .tool-action > summary::-webkit-details-marker {
    display: none;
  }
  .tool-action[open] > summary {
    background: var(--c-surface-2);
  }
  p {
    margin: 4px 0;
    overflow-wrap: anywhere;
  }
  .tool-disclosure {
    margin-top: 8px;
    padding: 8px 10px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface-2);
    text-align: start;
  }
</style>
