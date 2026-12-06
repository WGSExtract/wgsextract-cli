<script lang="ts">
  import { onMount } from "svelte";
  import Status from "../components/Status.svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { text } from "../strings.ts";
  import { desktop, type DesktopSettings, type Inventory, type Tool } from "./api.ts";
  import SetupLog from "./SetupLog.svelte";
  import ToolAction from "./ToolAction.svelte";
  import ToolHealth from "./ToolHealth.svelte";
  import { appendLog, installAllowed, streamSetup } from "./setup-run.ts";
  import { settingsText as t } from "./strings.ts";
  import { downloadSource, inventoryGroups } from "./tool-inventory.ts";
  let {
    demo = false,
    docsAllowed = false,
    settings,
    requested,
    returnTo,
    changed,
  }: {
    demo?: boolean;
    docsAllowed?: boolean;
    settings?: DesktopSettings;
    requested?: string;
    returnTo?: string;
    changed: () => void;
  } = $props();
  let inventory = $state<Inventory>();
  let checking = $state(false);
  let active = $state<AbortController>();
  let running = $state<{ tool: Tool; action: "install" | "remove" }>();
  let status = $state("");
  let error = $state("");
  let log = $state("");
  const controller = new AbortController();
  const listed = $derived(inventory?.status === "ok" ? inventory.tools : []);
  const optional = $derived(inventoryGroups(listed));
  const target = $derived(listed.find(({ name }) => name === requested));
  const canDownload = $derived(installAllowed(settings?.network));
  let filter = $state("all");
  let query = $state("");
  let table = $state<HTMLTableElement>();
  const required = $derived(listed.filter((tool) => tool.group === "mandatory" && matchesFilter(tool)));
  const groups = $derived(optional.filter((group) => group.tools.some(matchesFilter)));
  $effect(() => {
    const row = requested && table?.querySelector<HTMLElement>("[data-requested]");
    if (row) {
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: "center", inline: "nearest" });
    }
  });

  function matchesFilter(tool: Tool) {
    if (filter !== "all" && (filter === "installed") !== (tool.status === "installed")) return false;
    const term = query.trim().toLocaleLowerCase();
    if (!term) return true;
    const haystack = [tool.name, tool.group, tool.environment, tool.status, tool.version, tool.note]
      .filter(Boolean)
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(term);
  }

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
    if (!demo) void check();
    return () => {
      controller.abort();
      active?.abort();
    };
  });

  async function changeTool(tool: Tool, action: "install" | "remove") {
    if (!settings || active || checking || (action === "install" && (!canDownload || !downloadSource(tool)))) return;
    const request = (active = new AbortController());
    running = { tool, action };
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
      if (!controller.signal.aborted) changed();
    } catch (cause) {
      status = request.signal.aborted ? t.toolCancelled : "";
      if (!request.signal.aborted) error = cause instanceof Error ? cause.message : t.toolFailed;
    } finally {
      running = undefined;
      if (!controller.signal.aborted) await check();
      active = undefined;
    }
  }
</script>

<div class="tool-inventory utility-page">
  {#if returnTo}<a class="ui-button return-link" data-size="small" href={returnTo}>{t.returnToTask}</a>{/if}
  <div class="heading">
    <div>
      <h1>{text.programTools}</h1>
      <p>{t.toolsHelp}</p>
    </div>
    {#if !demo}
      <div class="utility-actions">
        <a class="ui-button" data-kind="quiet" href="#setup">{t.setupLink}</a>
        <button type="button" class="ui-button" disabled={checking || !!active} onclick={check}>
          {t.check}
        </button>
      </div>
    {/if}
  </div>
  {#if demo}<p>{t.demo}</p>{/if}
  {#if checking}<p role="status">{t.checking}</p>{/if}
  {#if status}<p role="status">{status}</p>{/if}
  {#if error}<p role="alert">{error}</p>{/if}
  <SetupLog {log} />
  {#if inventory?.status === "ok"}
    {#snippet action(tool: Tool, kind: "install" | "remove", focused = false, members?: string[])}
      <ToolAction
        {tool}
        action={kind}
        {focused}
        {members}
        {canDownload}
        busy={checking || !!active || !settings}
        working={running?.tool.name === tool.name && running.action === kind}
        cancel={() => active?.abort()}
        run={() => changeTool(tool, kind)}
      />
    {/snippet}
    {#snippet row(tool: Tool, install?: Tool, remove?: Tool, managedByGroup = false)}
      {@const focused = tool.name === requested}
      {@const showUpdate = tool.group === "mandatory" && (tool.status === "missing" || tool.status === "blocked")}
      {@const showCheck = !install && !remove && !showUpdate && !managedByGroup && tool.status !== "unavailable"}
      {@const hasAction = Boolean(install || remove || showUpdate || showCheck)}
      <tr data-requested={focused || undefined} tabindex={focused ? -1 : undefined}>
        <th scope="row" aria-label={tool.group === "mandatory" ? `${tool.name} ${t.mandatory}` : tool.name}>
          <div class="inventory-row-title">
            <span>{tool.name}</span>
            {#if tool.group === "mandatory"}<span class="tag">{t.mandatory}</span>{/if}
          </div>
          {#if focused}<small class="requested-label">{t.dependencySetup(tool.name)}</small>{/if}
          {#if tool.location || tool.note || tool.provenance || (tool.license && !install)}
            <details class="tool-details">
              <summary>{t.toolDiagnostic}</summary>
              {#if tool.location}<code>{tool.location}</code>{/if}
              {#if tool.note}<p>{tool.note}</p>{/if}
              {#if tool.provenance}
                <p><strong>{t.toolProvenance}</strong></p>
                <p>{tool.provenance.summary}</p>
                <p>{tool.provenance.organization}</p>
                <code>{tool.provenance.source}</code>
                <p>{tool.provenance.license}</p>
              {/if}
              {#if tool.license && !install}
                <p><strong>{tool.license.name}</strong>: {tool.license.terms}</p>
                <code>{tool.license.url}</code>
              {/if}
            </details>
          {/if}
        </th>
        <td data-label={t.toolStatus}>
          <Status tone={tool.status === "installed" ? "ready" : tool.status === "blocked" ? "needs_fix" : "neutral"}>
            {t.toolStatuses[tool.status]}
          </Status>
        </td>
        <td class="tool-version" data-label={t.toolVersion}>
          {tool.version ?? (tool.status === "installed" ? t.toolVersionUnknown : "—")}
        </td>
        <td data-actions data-empty={!hasAction || undefined}>
          <div class="inventory-row-actions">
            {#if install}{@render action(install, "install", focused)}{/if}
            {#if remove}{@render action(remove, "remove")}{/if}
            {#if showUpdate}
              <a class="utility-button" href="#setup">{t.updateInSetup}</a>
            {/if}
            {#if showCheck}
              <button
                class="utility-button"
                type="button"
                disabled={checking || !!active}
                aria-label={`${t.check}: ${tool.name}`}
                onclick={check}
              >
                {t.check}
              </button>
            {/if}
            {#if !hasAction}<span class="action-empty">—</span>{/if}
          </div>
        </td>
      </tr>
    {/snippet}
    {#if requested && !target}<p role="status">{t.toolNotListed(requested)}</p>{/if}
    <div class="setup-tool-check"><ToolHealth tools={listed} /></div>
    <section class="utility-section" aria-labelledby="tool-inventory-title">
      <div class="inventory-toolbar inventory-heading">
        <div>
          <h2 id="tool-inventory-title">{t.toolInventory}</h2>
          {#if inventory.cliVersion}<p class="utility-caption">{t.cliVersion(inventory.cliVersion)}</p>{/if}
        </div>
        <div class="inventory-controls">
          <label class="inventory-filter">
            <span>{t.toolFilter}</span>
            <select bind:value={filter} disabled={!!active}>
              <option value="all">{t.toolsAll}</option>
              <option value="installed">{t.toolStatuses.installed}</option>
              <option value="not-installed">{t.toolsNotInstalled}</option>
            </select>
          </label>
          <input
            type="search"
            class="inventory-search"
            bind:value={query}
            disabled={!!active}
            placeholder={t.searchTools}
            aria-label={t.searchTools}
          />
        </div>
      </div>
      {#if required.length || groups.length}
        <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the tool inventory.) -->
        <div class="sheet table-scroll" tabindex="0" role="region" aria-labelledby="tool-inventory-title">
          <table bind:this={table} class="data-table inventory-table" aria-labelledby="tool-inventory-title">
            <thead>
              <tr>
                <th scope="col">{t.toolName}</th>
                <th scope="col">{t.toolStatus}</th>
                <th scope="col">{t.toolVersion}</th>
                <th scope="col">{t.toolActions}</th>
              </tr>
            </thead>
            <tbody>
              {#each required as tool (tool.name)}
                {@render row(tool)}
              {/each}
            </tbody>
            {#each groups as group (group.id)}
              {@const members = group.tools.map(({ name }) => name)}
              {@const shared = group.tools.length > 1 && !!group.environment}
              {@const focusedInstall =
                shared && group.tools.find((tool) => tool === target && tool.canInstall && matchesFilter(tool))}
              {@const groupHasAction = Boolean((group.install && !focusedInstall) || group.remove)}
              {@const managedByGroup = shared && Boolean(group.install || group.remove)}
              <tbody class:shared-group={shared}>
                {#if shared}
                  <tr class="tool-group">
                    <th scope="rowgroup" colspan="3">{t.toolGroup(group.environment ?? "")}</th>
                    <td data-actions data-empty={!groupHasAction || undefined}>
                      <div class="inventory-row-actions">
                        {#if group.install && !focusedInstall}{@render action(
                            group.install,
                            "install",
                            false,
                            members
                          )}{/if}
                        {#if group.remove}{@render action(group.remove, "remove", false, members)}{/if}
                      </div>
                    </td>
                  </tr>
                {/if}
                {#each group.tools.filter(matchesFilter) as tool (tool.name)}
                  {@render row(
                    tool,
                    shared ? (focusedInstall === tool ? tool : undefined) : group.install,
                    shared ? undefined : group.remove,
                    managedByGroup
                  )}
                {/each}
              </tbody>
            {/each}
          </table>
        </div>
      {:else}
        <p role="status">{t.toolsNoMatches}</p>
      {/if}
    </section>
  {:else if inventory}
    <p role="alert">{t.checkFailures[inventory.status]}</p>
    <a class="ui-button" data-size="small" href="#setup">{t.setupLink}</a>
  {/if}
  {#if docsAllowed}
    <p class="tools-docs-link">
      <ExternalLink href="https://wgsextract.github.io/wgsextract-cli/installation.html">{t.installHelp}</ExternalLink>
    </p>
  {/if}
</div>

<style>
  .return-link {
    margin-block-end: var(--sp-2);
  }
  .inventory-heading {
    margin-bottom: var(--sp-2);
  }
  .inventory-heading :is(h2, p) {
    margin: 0;
  }
  .tool-version {
    font-variant-numeric: tabular-nums;
  }
  .action-empty {
    color: var(--c-text-3);
    font-size: var(--fs-xs);
  }
  .tools-docs-link {
    margin-block-start: var(--sp-3);
    font-size: var(--fs-sm);
  }
  @media (min-width: 721px) {
    .data-table {
      table-layout: fixed;
    }
    thead th:nth-child(1) {
      width: 28%;
    }
    thead th:nth-child(2) {
      width: 20%;
    }
    thead th:nth-child(3) {
      width: 14%;
    }
    .shared-group th[scope="row"] {
      padding-inline-start: var(--sp-6);
    }
  }
  .data-table :is(td, th) {
    overflow-wrap: anywhere;
  }
  .tool-group {
    background: var(--c-surface-2);
  }
  [data-requested] {
    background: var(--c-surface-2);
    outline: 1px solid var(--c-primary);
    outline-offset: -1px;
  }
  .requested-label,
  .tool-details code {
    display: block;
  }
  .tool-details {
    margin-top: 4px;
    font-size: var(--fs-xs);
    color: var(--c-text-3);
    font-weight: 400;
  }
  .requested-label,
  .tool-details :is(p, code) {
    color: var(--c-text-2);
    font-weight: 400;
  }
  .tool-details :is(p, code) {
    margin: var(--sp-1) 0;
  }
  .tool-details code {
    font-size: var(--fs-xs);
  }
  summary {
    cursor: pointer;
  }
</style>
