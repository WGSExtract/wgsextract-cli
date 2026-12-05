<script lang="ts">
  import { onMount } from "svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { desktop, type Inventory } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  import { lifecycleActions } from "./tool-inventory.ts";
  let { demo, docsAllowed }: { demo: boolean; docsAllowed: boolean } = $props();
  let inventory = $state<Inventory>();
  let checking = $state(false);
  const controller = new AbortController();
  const lifecycle = $derived(lifecycleActions(inventory?.status === "ok" ? inventory.tools : []));
  async function check() {
    checking = true;
    inventory = undefined;
    try {
      inventory = await desktop<Inventory>("next/tools", { diagnostics: true }, controller.signal);
    } catch {
      if (!controller.signal.aborted) inventory = { status: "check_failed" };
    } finally {
      checking = false;
    }
  }
  onMount(() => {
    if (!demo) void check();
    return () => controller.abort();
  });
</script>

<div class="utility-page tool-inventory">
  <div class="heading">
    <div>
      <h1>{t.tools}</h1>
      <p>{t.toolsHelp}</p>
    </div>
    {#if !demo}<button type="button" class="ui-button" disabled={checking} onclick={check}>{t.check}</button>{/if}
  </div>
  {#if demo}<p>{t.demo}</p>{/if}
  {#if checking}<p role="status">{t.checking}</p>{/if}
  {#if inventory?.status === "ok"}
    <section class="utility-section">
      <h2 id="tool-inventory-title">{t.toolInventory}</h2>
      {#if inventory.cliVersion}<p class="utility-caption">{t.cliVersion(inventory.cliVersion)}</p>{/if}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the tool inventory.) -->
      <div class="sheet table-scroll" tabindex="0" role="region" aria-labelledby="tool-inventory-title">
        <table class="data-table" aria-labelledby="tool-inventory-title">
          <thead>
            <tr>
              <th scope="col">{t.toolName}</th><th scope="col">{t.toolStatus}</th>
              <th scope="col">{t.toolDetails}</th><th scope="col">{t.toolEnvironment}</th>
            </tr>
          </thead>
          <tbody>
            {#each [...inventory.tools.filter((tool) => tool.group === "mandatory"), ...inventory.tools.filter((tool) => tool.group === "optional")] as tool (tool.name)}
              <tr>
                <th scope="row">
                  <span class="tool-name">{tool.name}</span>{#if tool.group === "mandatory"}<small>
                      {` · ${t.mandatory}`}
                    </small>{/if}
                </th>
                <td>{t.toolStatuses[tool.status]}</td>
                <td>
                  {#if tool.location || tool.note}
                    <details>
                      <summary>{tool.version ?? t.toolDiagnostic}</summary>
                      {#if tool.location}<code>{tool.location}</code>{/if}
                      {#if tool.note}<small>{tool.note}</small>{/if}
                    </details>
                  {:else if tool.status === "installed"}
                    {tool.version ?? t.toolVersionUnknown}
                  {:else if tool.status === "missing"}
                    {t.toolMissing}
                  {:else}
                    —
                  {/if}
                </td>
                <td>
                  {tool.environment ? (tool.environment === "jartools" ? t.managedArtifacts : tool.environment) : "—"}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>
    <section class="utility-section">
      <h2>{t.environmentLifecycle}</h2>
      <p class="utility-caption">{t.environmentHelp}</p>
      {#if lifecycle.length}
        <ul class="sheet sheet-rows utility-list">
          {#each lifecycle as [name, actions] (name)}
            <li class="sheet-row">
              <strong class="sheet-row-main">{name}</strong>
              <div>
                {#if actions.install?.licenseAcceptanceRequired}
                  {@const tool = actions.install}
                  <details class="tool-license">
                    <summary>{t.reviewToolLicense(tool.name)}</summary>
                    {#if tool.license}
                      <p><strong>{tool.license.name}</strong>: {tool.license.terms}</p>
                      <p>{t.readToolLicense} <code>{tool.license.url}</code></p>
                      <p>
                        {t.installAfterAcceptance} <code>wgsextract deps install {tool.name} --accept-license</code>
                      </p>
                    {:else}
                      <p>{t.toolLicenseUnavailable}</p>
                    {/if}
                  </details>
                {:else if actions.install}
                  <span>{t.environmentInstall}: <code>wgsextract deps install {actions.install.name}</code></span>
                {/if}
                {#if actions.remove}<span>
                    {t.environmentUninstall}: <code>wgsextract deps uninstall {actions.remove}</code>
                  </span>{/if}
              </div>
            </li>
          {/each}
        </ul>
      {:else}
        <p>{t.environmentEmpty}</p>
      {/if}
    </section>
  {:else if inventory}
    <p role="alert">{t.checkFailures[inventory.status]}</p>
    <a href="#setup">{t.setupLink}</a>
  {/if}
  {#if docsAllowed}
    <p>
      <ExternalLink href="https://wgsextract.github.io/wgsextract-cli/installation.html">{t.installHelp}</ExternalLink>
    </p>
  {/if}
</div>

<style>
  table th:first-child {
    width: 30%;
  }
  table td:nth-child(3) {
    width: 32%;
  }
  .tool-name {
    display: inline-block;
    max-width: 100%;
  }
  th small {
    white-space: nowrap;
  }
  table :is(code, td small),
  li span {
    display: block;
  }
  table small,
  table code {
    color: var(--c-text-2);
    font-weight: 400;
  }
  table code {
    font-size: var(--fs-xs);
  }
  summary {
    cursor: pointer;
  }
  .tool-license p {
    margin: 4px 0 0;
    font-size: var(--fs-sm);
  }
</style>
