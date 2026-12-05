<script lang="ts">
  import { onMount } from "svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { desktop, type DesktopSettings, type Inventory, type Tool } from "./api.ts";
  import SetupLog from "./SetupLog.svelte";
  import ToolAction from "./ToolAction.svelte";
  import ToolHealth from "./ToolHealth.svelte";
  import { appendLog, installAllowed, streamSetup } from "./setup-run.ts";
  import { settingsText as t } from "./strings.ts";
  import { downloadSource, lifecycleActions } from "./tool-inventory.ts";
  let {
    demo = false,
    docsAllowed = false,
    settings,
    embedded = false,
    provided,
    requested,
    refresh,
  }: {
    demo?: boolean;
    docsAllowed?: boolean;
    settings?: DesktopSettings;
    embedded?: boolean;
    provided?: Inventory;
    requested?: string;
    refresh?: () => void;
  } = $props();
  let inventory = $state<Inventory>();
  const current = $derived(embedded ? provided : inventory);
  let checking = $state(false);
  let active = $state<AbortController>();
  let status = $state("");
  let error = $state("");
  let log = $state("");
  const controller = new AbortController();
  const listed = $derived(current?.status === "ok" ? current.tools : []);
  const lifecycle = $derived(lifecycleActions(listed));
  const target = $derived(listed.find(({ name }) => name === requested));
  const focusedLifecycle = $derived(target && lifecycleActions([target])[0]);
  const canDownload = $derived(installAllowed(settings?.network));
  let targetRow = $state<HTMLElement>();
  $effect(() => {
    if (requested && targetRow) targetRow.focus();
  });

  async function check() {
    checking = true;
    try {
      inventory = await desktop<Inventory>(
        "next/tools",
        { diagnostics: true },
        controller.signal,
        settings?.workspaceRevision
      );
    } catch {
      if (!controller.signal.aborted) inventory = { status: "check_failed" };
    } finally {
      checking = false;
    }
  }
  onMount(() => {
    if (!demo && !embedded) void check();
    return () => {
      controller.abort();
      active?.abort();
    };
  });

  async function changeTool(tool: Tool, action: "install" | "remove") {
    if (!settings || active || checking || (action === "install" && (!canDownload || !downloadSource(tool)))) return;
    const request = (active = new AbortController());
    status = t.installRunning;
    error = log = "";
    try {
      const result = await streamSetup(
        "next/setup/tool/stream",
        {
          setupRevision: settings.setupRevision,
          action,
          tool: tool.name,
          ...(action === "install" && { allowDownload: true }),
          ...(action === "install" &&
            tool.licenseAcceptanceRequired &&
            tool.license && {
              acceptLicense: true,
              licenseURL: tool.license.url,
            }),
        },
        request.signal,
        settings.workspaceRevision,
        (event) => {
          if (event.type === "output") log = appendLog(log, event.text);
        }
      );
      if (result.exitCode !== 0) throw new Error(t.toolFailed);
      status = t.toolFinished;
    } catch (cause) {
      status = request.signal.aborted ? t.toolCancelled : "";
      if (!request.signal.aborted) error = cause instanceof Error ? cause.message : t.toolFailed;
    } finally {
      if (!controller.signal.aborted) {
        if (refresh) refresh();
        else await check();
      }
      active = undefined;
    }
  }
</script>

<div class="tool-inventory" class:utility-page={!embedded}>
  {#if !embedded}
    <div class="heading">
      <div>
        <h1>{t.tools}</h1>
        <p>{t.toolsHelp}</p>
      </div>
      {#if !demo}<button type="button" class="ui-button" disabled={checking || !!active} onclick={check}>
          {t.check}
        </button>{/if}
    </div>
  {/if}
  {#if demo}<p>{t.demo}</p>{/if}
  {#if checking}<p role="status">{t.checking}</p>{/if}
  {#if status}<p role="status">{status}</p>{/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if active && status === t.installRunning}
    <button type="button" class="utility-button" onclick={() => active?.abort()}>{t.cancel}</button>
  {/if}
  <SetupLog {log} />
  {#if current?.status === "ok"}
    {#if !embedded}<div class="setup-tool-check"><ToolHealth tools={listed} /></div>{/if}
    {#snippet environment(name: string, actions: (typeof lifecycle)[number][1], focused: boolean)}
      <strong class="sheet-row-main">{name}</strong>
      <div>
        {#if actions.install}
          {@const tool = actions.install}
          <ToolAction
            {tool}
            action="install"
            {focused}
            {canDownload}
            busy={checking || !!active || !settings}
            run={() => changeTool(tool, "install")}
          />
        {/if}
        {#if actions.remove}
          {@const tool = actions.remove}
          <ToolAction
            {tool}
            action="remove"
            busy={checking || !!active || !settings}
            {canDownload}
            run={() => changeTool(tool, "remove")}
          />
        {/if}
      </div>
    {/snippet}
    {#if requested}
      <section class="utility-section" aria-label={t.dependencySetup(requested)} tabindex="-1" bind:this={targetRow}>
        <h2>{t.dependencySetup(requested)}</h2>
        {#if focusedLifecycle}
          <div class="sheet sheet-pad">{@render environment(focusedLifecycle[0], focusedLifecycle[1], true)}</div>
        {:else if target}
          <p>{t.toolStatuses[target.status]}{target.note ? ` · ${target.note}` : ""}</p>
        {:else}
          <p>{t.environmentEmpty}</p>
        {/if}
      </section>
    {/if}
    <section class="utility-section">
      <h2 id="tool-inventory-title">{t.toolInventory}</h2>
      {#if current.cliVersion}<p class="utility-caption">{t.cliVersion(current.cliVersion)}</p>{/if}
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
            {#each [...listed.filter((tool) => tool.group === "mandatory"), ...listed.filter((tool) => tool.group === "optional")] as tool (tool.name)}
              <tr>
                <th scope="row">
                  <span class="tool-name">{tool.name}</span>{#if tool.group === "mandatory"}<small>
                      {` · ${t.mandatory}`}
                    </small>{/if}
                </th>
                <td>{t.toolStatuses[tool.status]}</td>
                <td>
                  {#if tool.location || tool.note || tool.provenance}
                    <details>
                      <summary>{tool.version ?? t.toolDiagnostic}</summary>
                      {#if tool.location}<code>{tool.location}</code>{/if}
                      {#if tool.note}<small>{tool.note}</small>{/if}
                      {#if tool.provenance}
                        <small><strong>{t.toolProvenance}</strong></small>
                        <small>{tool.provenance.summary}</small>
                        <small>{tool.provenance.organization}</small>
                        <code>{tool.provenance.source}</code>
                        <small>{tool.provenance.license}</small>
                      {/if}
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
          {#each lifecycle.filter(([name]) => name !== focusedLifecycle?.[0]) as [name, actions] (name)}
            <li class="sheet-row">
              {@render environment(name, actions, false)}
            </li>
          {/each}
        </ul>
      {:else}
        <p>{t.environmentEmpty}</p>
      {/if}
    </section>
  {:else if current && !embedded}
    <p role="alert">{t.checkFailures[current.status]}</p>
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
  .data-table :is(td, th) {
    padding-block: 6px;
    vertical-align: top;
  }
  .tool-name {
    display: inline-block;
    max-width: 100%;
  }
  th small {
    white-space: nowrap;
  }
  table :is(code, td small) {
    display: block;
  }
  table small,
  table code {
    color: var(--c-text-2);
    font-weight: 400;
  }
  table code {
    font-size: var(--fs-xs);
    overflow-wrap: anywhere;
  }
  summary {
    cursor: pointer;
  }
</style>
