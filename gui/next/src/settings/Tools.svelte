<script lang="ts">
  import { onMount, untrack } from "svelte";
  import { SITE_BASE_URL } from "../../../app/shared/docs-links.ts";
  import SortableHeader from "../components/SortableHeader.svelte";
  import StateSpinner from "../components/StateSpinner.svelte";
  import Status from "../components/Status.svelte";
  import TableControls from "../components/TableControls.svelte";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "../components/table-sort.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import { activeLocale, formatNumber, message } from "../locale.ts";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { text } from "../strings.ts";
  import { disallowedUse, resolveUseTypeState } from "../use-type.ts";
  import {
    cachedToolsInventory,
    checkToolInventory,
    rememberToolsInventory,
    type DesktopSettings,
    type Inventory,
    type Tool,
    type ToolCheckProgress,
  } from "./api.ts";
  import SetupLog from "./SetupLog.svelte";
  import ToolAction from "./ToolAction.svelte";
  import ToolActionDisclosure from "./ToolActionDisclosure.svelte";
  import ToolHealth from "./ToolHealth.svelte";
  import { appendLog, installAllowed, streamSetup } from "./setup-run.ts";
  import { settingsText as t } from "./strings.ts";
  import {
    downloadSource,
    inventoryGroups,
    matchesToolFilter,
    sortedToolInstall,
    sortTools,
    type ToolFilter,
    type ToolGroup,
    type ToolSortColumn,
  } from "./tool-inventory.ts";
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
  let inventory = $state<Inventory | undefined>(untrack(() => (demo ? undefined : cachedToolsInventory())));
  let checking = $state(false);
  let checkingForced = $state(false);
  let checkProgress = $state<ToolCheckProgress>();
  let active = $state<AbortController>();
  let running = $state<{ tool: Tool; action: "install" | "remove" }>();
  let status = $state("");
  let error = $state("");
  let log = $state("");
  const controller = new AbortController();
  const listed = $derived(inventory?.status === "ok" ? inventory.tools : []);
  const cliVersion = $derived(inventory?.status === "ok" ? inventory.cliVersion : undefined);
  const optional = $derived(inventoryGroups(listed));
  const target = $derived(listed.find(({ name }) => name === requested));
  const { installed, useType } = desktopLocation();
  const currentUseType = $derived(
    installed || !settings ? useType() : resolveUseTypeState({ installed: true, settings })
  );
  const canDownload = $derived(installAllowed(settings?.network));
  let filter = $state<ToolFilter>("all");
  let query = $state("");
  let sort = $state<TableSort<ToolSortColumn> | null>(null);
  let table = $state<HTMLTableElement>();
  let expandedActions = $state<Record<string, boolean>>({});
  const actionId = (rowName: string, kind: "install" | "remove") => `tool-${encodeURIComponent(rowName)}-${kind}`;
  const actionOpen = (id: string, focused: boolean) => expandedActions[id] ?? focused;

  function closeAction(id: string) {
    expandedActions[id] = false;
    document.getElementById(id)?.focus();
  }
  const matchesFilter = (tool: Tool) => matchesToolFilter(tool, filter, query);
  const matchingTools = $derived(listed.filter(matchesFilter));
  const sortedTools = $derived(sort ? sortTools(matchingTools, sort, activeLocale()) : []);
  const required = $derived(listed.filter((tool) => tool.group === "mandatory" && matchesFilter(tool)));
  const groups = $derived(optional.filter((group) => group.tools.some(matchesFilter)));
  const groupByTool = $derived(
    new Map<string, ToolGroup>(optional.flatMap((group) => group.tools.map((tool) => [tool.name, group])))
  );
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const sortColumns = $derived<ReadonlyArray<SortOption<ToolSortColumn>>>([
    { id: "name", label: t.toolName },
    { id: "status", label: t.toolStatus },
    { id: "version", label: t.toolVersion },
  ]);
  $effect(() => {
    const row = requested && table?.querySelector<HTMLElement>("[data-requested]");
    if (row) {
      row.focus({ preventScroll: true });
      scrollIntoScrollParent(row, { block: "center" });
    }
  });

  function toggleSort(column: ToolSortColumn) {
    sort = nextTableSort(sort, column);
  }

  function setSort(next: TableSort<ToolSortColumn> | null) {
    sort = next;
  }

  function clearFilters() {
    filter = "all";
    query = "";
  }

  async function check(force = false) {
    checking = true;
    checkingForced = force;
    checkProgress = undefined;
    error = "";
    try {
      const result = await checkToolInventory(
        true,
        controller.signal,
        settings?.workspaceRevision,
        (progress) => {
          if (!controller.signal.aborted) checkProgress = progress;
        },
        force
      );
      rememberToolsInventory(result);
      inventory = result;
    } catch {
      if (!controller.signal.aborted && !inventory) inventory = { status: "check_failed" };
      else if (!controller.signal.aborted) error = t.checkFailures.check_failed;
    } finally {
      checking = false;
      checkingForced = false;
      checkProgress = undefined;
    }
  }
  onMount(() => {
    if (!demo) void check(false);
    return () => {
      controller.abort();
      active?.abort();
    };
  });

  async function changeTool(tool: Tool, action: "install" | "remove") {
    if (
      !settings ||
      active ||
      checking ||
      (action === "install" && (!canDownload || !downloadSource(tool) || disallowedUse(tool.name, currentUseType)))
    ) {
      return;
    }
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
      expandedActions = {};
      if (!controller.signal.aborted) changed();
    } catch (cause) {
      status = request.signal.aborted ? t.toolCancelled : "";
      if (!request.signal.aborted) error = cause instanceof Error ? cause.message : t.toolFailed;
    } finally {
      running = undefined;
      if (!controller.signal.aborted) await check(true);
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
      <div class="refresh-slot">
        <div class="utility-actions">
          <a class="ui-button" data-kind="quiet" href="/next/setup">{t.setupLink}</a>
          <button type="button" class="ui-button" disabled={checking || !!active} onclick={() => void check(true)}>
            {t.check}
          </button>
        </div>
        <div class="refresh-status" role="status" aria-live="polite">
          {#if checking && inventory && !checkingForced}
            <StateSpinner />
            <span>{t.checking}</span>
          {/if}
        </div>
      </div>
    {/if}
  </div>
  {#if demo}<p>{t.demo}</p>{/if}
  {#if checking && (!inventory || checkingForced)}
    {@const checkingLabel = checkProgress ? t.checkingProgress(checkProgress.checked, checkProgress.total) : t.checking}
    <div class="sheet sheet-pad checking-panel" role="status">
      <div class="checking-header">
        <span class="checking-label">
          <StateSpinner />
          <span>{checkingLabel}</span>
        </span>
        {#if checkProgress}
          <span class="checking-percent">
            {formatNumber(checkProgress.checked / checkProgress.total, { style: "percent" })}
          </span>
        {/if}
      </div>
      {#if checkProgress}
        <progress aria-label={t.checking} max={checkProgress.total} value={checkProgress.checked}></progress>
      {:else}
        <progress aria-label={t.checking}></progress>
      {/if}
      {#if !inventory}
        <div class="checking-skeleton" aria-hidden="true">
          <span></span>
          <span></span>
          <span></span>
        </div>
      {/if}
    </div>
  {/if}
  {#if status}<p role="status">{status}</p>{/if}
  {#if error}<p role="alert">{error}</p>{/if}
  <SetupLog {log} />
  {#if inventory?.status === "ok"}
    {#snippet action(tool: Tool, kind: "install" | "remove", focused = false, members?: string[], rowName = tool.name)}
      {@const id = actionId(rowName, kind)}
      <ToolAction
        {tool}
        action={kind}
        {focused}
        {members}
        {id}
        open={actionOpen(id, focused)}
        toggle={() => (expandedActions[id] = !actionOpen(id, focused))}
      />
    {/snippet}
    {#snippet expansion(
      tool: Tool,
      kind: "install" | "remove",
      focused = false,
      members?: string[],
      rowName = tool.name
    )}
      {@const restriction = disallowedUse(tool.name, currentUseType, activeLocale())}
      {@const id = actionId(rowName, kind)}
      <tr class="tool-expansion" hidden={!actionOpen(id, focused)}>
        <td colspan="4" id={`${id}-disclosure`} aria-labelledby={id}>
          {#if actionOpen(id, focused)}
            <ToolActionDisclosure
              {tool}
              action={kind}
              {focused}
              {members}
              {canDownload}
              {restriction}
              busy={checking || !!active || !settings}
              working={running?.tool.name === tool.name && running.action === kind}
              close={() => closeAction(id)}
              cancel={() => active?.abort()}
              run={() => changeTool(tool, kind)}
            />
          {/if}
        </td>
      </tr>
    {/snippet}
    {#snippet row(tool: Tool, install?: Tool, remove?: Tool, managedByGroup = false, members?: string[])}
      {@const focused = tool.name === requested}
      {@const restriction = disallowedUse(tool.name, currentUseType, activeLocale())}
      {@const showUpdate = tool.group === "mandatory" && (tool.status === "missing" || tool.status === "blocked")}
      {@const showCheck = !install && !remove && !showUpdate && !managedByGroup && tool.status !== "unavailable"}
      {@const hasAction = Boolean(install || remove || showUpdate || showCheck)}
      <tr data-requested={focused || undefined} tabindex={focused ? -1 : undefined}>
        <th scope="row" aria-label={tool.name}>
          <div class="inventory-row-title">
            <span>{tool.name}</span>
            {#if restriction?.status === "disallowed"}
              <span class="tag" data-kind="plain">{message("next.policy.unavailableTag")}</span>
            {/if}
          </div>
          {#if focused}<small class="requested-label">{t.dependencySetup(tool.name)}</small>{/if}
          {#if restriction}<UseTypeNotice restrictions={[restriction]} compact />{/if}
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
        <td
          class="tool-version"
          class:tool-version-unknown={tool.version == null && tool.status === "installed"}
          data-label={t.toolVersion}
        >
          {tool.version ?? (tool.status === "installed" ? t.toolVersionUnknown : "—")}
        </td>
        <td data-actions data-empty={!hasAction || undefined}>
          <div class="inventory-row-actions">
            {#if install}{@render action(install, "install", focused, members, tool.name)}{/if}
            {#if remove}{@render action(remove, "remove", false, members, tool.name)}{/if}
            {#if showUpdate}
              <a class="utility-button" href="/next/setup">{t.updateInSetup}</a>
            {/if}
            {#if showCheck}
              <button
                class="utility-button"
                type="button"
                disabled={checking || !!active}
                aria-label={`${t.check}: ${tool.name}`}
                onclick={() => void check(true)}
              >
                {t.check}
              </button>
            {/if}
            {#if !hasAction}<span class="action-empty">—</span>{/if}
          </div>
        </td>
      </tr>
      {#if install}{@render expansion(install, "install", focused, members, tool.name)}{/if}
      {#if remove}{@render expansion(remove, "remove", false, members, tool.name)}{/if}
    {/snippet}
    {#if requested && !target}<p role="status">{t.toolNotListed(requested)}</p>{/if}
    <div class="program-inventory-summary"><ToolHealth tools={listed} /></div>
    <section class="utility-section" aria-labelledby="tool-inventory-title" aria-busy={checking || undefined}>
      <TableControls
        bind:query
        searchLabel={t.searchTools}
        disabled={!!active}
        {sort}
        {sortColumns}
        onSortChange={setSort}
        total={listed.length}
        shown={matchingTools.length}
        {filtering}
        noMatchesMessage={t.toolsNoMatches}
        onClearFilters={clearFilters}
      >
        {#snippet leading()}
          <h2 id="tool-inventory-title">{t.toolInventory}</h2>
          {#if cliVersion}<p class="utility-caption">{t.cliVersion(cliVersion)}</p>{/if}
        {/snippet}
        {#snippet filters()}
          <label class="inventory-filter">
            <span>{t.toolFilter}</span>
            <select bind:value={filter} disabled={!!active}>
              <option value="all">{t.toolsAll}</option>
              <option value="installed">{t.toolStatuses.installed}</option>
              <option value="not-installed">{t.toolsNotInstalled}</option>
            </select>
          </label>
        {/snippet}
      </TableControls>
      {#if matchingTools.length}
        <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the tool inventory.) -->
        <div class="sheet table-scroll" tabindex="0" role="region" aria-labelledby="tool-inventory-title">
          <table bind:this={table} class="data-table inventory-table" aria-labelledby="tool-inventory-title">
            <thead>
              <tr>
                <SortableHeader column="name" label={t.toolName} {sort} disabled={!!active} onSort={toggleSort} />
                <SortableHeader column="status" label={t.toolStatus} {sort} disabled={!!active} onSort={toggleSort} />
                <SortableHeader column="version" label={t.toolVersion} {sort} disabled={!!active} onSort={toggleSort} />
                <th scope="col" class="actions-col">{t.toolActions}</th>
              </tr>
            </thead>
            {#if sort}
              <tbody>
                {#each sortedTools as tool (tool.name)}
                  {@const group = groupByTool.get(tool.name)}
                  {@const shared = Boolean(group && group.tools.length > 1 && group.environment)}
                  {@const members = shared && group ? group.tools.map(({ name }) => name) : undefined}
                  {@render row(tool, sortedToolInstall(tool, group, requested), group?.remove, false, members)}
                {/each}
              </tbody>
            {:else}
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
                    {#if group.install && !focusedInstall}{@render expansion(
                        group.install,
                        "install",
                        false,
                        members
                      )}{/if}
                    {#if group.remove}{@render expansion(group.remove, "remove", false, members)}{/if}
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
            {/if}
          </table>
        </div>
      {:else if !listed.length}
        <p role="status">{t.toolsNoMatches}</p>
      {/if}
    </section>
  {:else if inventory}
    <p role="alert">{t.checkFailures[inventory.status]}</p>
    <a class="ui-button" data-size="small" href="/next/setup">{t.setupLink}</a>
  {/if}
  {#if docsAllowed}
    <p class="tools-docs-link">
      <ExternalLink href={`${SITE_BASE_URL}/install.html`}>{t.installHelp}</ExternalLink>
    </p>
  {/if}
</div>

<style>
  .return-link {
    margin-block-end: var(--sp-2);
  }
  .checking-panel {
    display: grid;
    gap: 10px;
    margin-block-end: var(--sp-3);
  }
  .checking-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-2);
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  .checking-label {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .checking-percent {
    font-variant-numeric: tabular-nums;
    color: var(--c-text-3);
  }
  .checking-skeleton {
    display: grid;
    gap: 8px;
    margin-top: 2px;
  }
  .checking-skeleton span {
    display: block;
    height: 10px;
    width: 52%;
    border-radius: 4px;
    background: var(--c-surface-3);
  }
  .checking-skeleton span:nth-child(1) {
    width: 60%;
    height: 12px;
  }
  .checking-skeleton span:nth-child(3) {
    width: 40%;
  }
  .tool-version {
    font-variant-numeric: tabular-nums;
  }
  .tool-version-unknown {
    color: var(--c-text-3);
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
    thead :global(th:nth-child(1)) {
      width: 56%;
    }
    thead :global(th:nth-child(2)) {
      width: 13%;
    }
    thead :global(th:nth-child(3)) {
      width: 15%;
    }
    thead :global(th:nth-child(4)) {
      width: 16%;
    }
    .tool-version {
      white-space: nowrap;
      overflow-wrap: normal;
    }
    .inventory-row-actions {
      gap: var(--sp-2);
    }
    .inventory-row-actions :global(:is(.utility-button, button, a)) {
      white-space: nowrap;
    }
    .shared-group th[scope="row"] {
      padding-inline-start: var(--sp-6);
    }
  }
  .data-table :is(td, th) {
    overflow-wrap: anywhere;
  }
  .data-table.inventory-table .tool-expansion > td {
    padding: 0;
    text-align: start;
  }
  .tool-expansion[hidden] {
    display: none;
  }
  @media (max-width: 720px) {
    .inventory-table tbody .tool-expansion:not([hidden]) {
      margin-block-start: calc(-1 * var(--sp-2));
      padding: 0;
      overflow: hidden;
      border-start-start-radius: 0;
      border-start-end-radius: 0;
    }
    .inventory-table tbody tr:has(+ .tool-expansion:not([hidden])),
    .inventory-table tbody tr:has(+ .tool-expansion[hidden] + .tool-expansion:not([hidden])) {
      border-end-start-radius: 0;
      border-end-end-radius: 0;
    }
  }
  .tool-group {
    background: var(--c-surface-2);
  }
  .tool-group th[scope="rowgroup"] {
    font-size: var(--fs-sm);
    font-weight: 600;
    color: var(--c-text);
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
