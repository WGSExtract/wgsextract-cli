<script lang="ts">
  import SortableHeader from "../components/SortableHeader.svelte";
  import Status from "../components/Status.svelte";
  import TableControls from "../components/TableControls.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "../components/table-sort.ts";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j } from "../jobs/text.ts";
  import { activeLocale, message } from "../locale.ts";
  import { settingsText } from "../settings/strings.ts";
  import { text } from "../strings.ts";
  import type { DownloadSelection, Inventory } from "./api.ts";
  import { filterDataRows, sortDataRows, type DataFilter, type DataRow, type DataSortColumn } from "./data-rows.ts";
  import ResourceAction from "./ResourceAction.svelte";
  import { resourceText } from "./resource-text.ts";
  import RowTransferProgress from "./RowTransferProgress.svelte";
  import { referenceText as t } from "./strings.ts";
  import VepCache from "./VepCache.svelte";

  let {
    inventory,
    rows,
    store,
    busy,
    stopping,
    review,
    changed,
    stopTransfer,
  }: {
    inventory: Inventory;
    rows: DataRow[];
    store: JobsStore;
    busy: boolean;
    stopping?: string;
    review: (item: DownloadSelection) => void;
    changed: () => void;
    stopTransfer: (job: Job) => void;
  } = $props();

  let filter = $state<DataFilter>("all");
  let query = $state("");
  let sort = $state<TableSort<DataSortColumn> | null>(null);

  const r = $derived(resourceText());
  const library = $derived(inventory.status.referenceLibrary.path);
  const canRemove = $derived(inventory.resourceRemovalAllowed === true);
  const canDownload = $derived(inventory.downloadsAvailable === true);
  const filtered = $derived(filterDataRows(rows, filter, query));
  const visible = $derived(sortDataRows(filtered, sort, activeLocale()));
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const sortColumns = $derived<ReadonlyArray<SortOption<DataSortColumn>>>([
    { id: "name", label: t.name },
    { id: "build", label: t.build },
    { id: "state", label: t.state },
  ]);

  function toggleSort(column: DataSortColumn) {
    sort = nextTableSort(sort, column);
  }

  function setSort(next: TableSort<DataSortColumn> | null) {
    sort = next;
  }

  function clearFilters() {
    filter = "all";
    query = "";
  }
</script>

<section class="table-section" aria-label={text.references}>
  <TableControls
    bind:query
    searchLabel={t.searchData}
    {sort}
    {sortColumns}
    onSortChange={setSort}
    total={rows.length}
    shown={visible.length}
    {filtering}
    noMatchesMessage={t.noMatches}
    onClearFilters={clearFilters}
  >
    {#snippet filters()}
      <label class="inventory-filter">
        <span>{t.filterStatus}</span>
        <select bind:value={filter}>
          <option value="all">{t.filterAll}</option>
          <option value="installed">{t.filterInstalled}</option>
          <option value="not-installed">{t.filterNotInstalled}</option>
          <option value="viewer">{t.filterViewer}</option>
        </select>
      </label>
    {/snippet}
  </TableControls>

  {#if visible.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
    <div class="sheet table-scroll" tabindex="0" role="region" aria-label={text.references}>
      <table class="data-table inventory-table" aria-label={text.references}>
        <thead>
          <tr>
            <SortableHeader column="name" label={t.name} {sort} onSort={toggleSort} />
            <SortableHeader column="build" label={t.build} {sort} onSort={toggleSort} />
            <SortableHeader column="state" label={t.state} {sort} onSort={toggleSort} />
            <th scope="col">{t.action}</th>
          </tr>
        </thead>
        <tbody>
          {#each visible as row (row.id)}
            {@const actionEmpty =
              !row.activeJob &&
              ((row.kind === "bootstrap" && row.state === "installed") ||
                (row.kind === "ancestry" && row.state !== "missing") ||
                (row.kind === "vep" && !row.manageable))}
            <tr>
              <th scope="row" aria-label={row.name}>
                <div class="inventory-row-title">
                  <span>{row.name}</span>
                  {#if row.viewer}<span class="tag" data-kind="plain">{t.viewerTag}</span>{/if}
                </div>
                {#if row.kind === "bootstrap"}
                  <small class="row-meta">{row.detail}</small>
                {:else if row.source}
                  <small class="row-meta">{row.source}</small>
                {/if}
                {#if row.kind === "managed" && row.scopeNote}
                  <small class="row-meta">{row.scopeNote}</small>
                {/if}
                {#if row.kind === "vep" && row.cache.versions.length}
                  <small class="row-meta">
                    {row.cache.versions
                      .map((entry) =>
                        row.cache.states?.[entry] ? `${entry} · ${r.state(row.cache.states[entry])}` : entry
                      )
                      .join(", ")}
                  </small>
                {/if}
              </th>
              <td data-label={t.build}>{row.build}</td>
              <td data-label={t.state}>
                {#if row.activeJob}
                  <RowTransferProgress job={row.activeJob} name={row.name} {store} />
                {:else if row.kind === "bootstrap"}
                  <Status tone={row.state === "installed" ? "ready" : row.state === "update" ? "needs_fix" : "neutral"}>
                    {row.state === "update"
                      ? t.updateAvailable
                      : row.state === "installed"
                        ? t.status.installed
                        : t.status.missing}
                  </Status>
                {:else if row.kind === "annotation" || (row.kind === "managed" && row.scope === "multi")}
                  {@const firstState = row.builds[0]?.state}
                  {@const shared = Boolean(firstState) && row.builds.every((item) => item.state === firstState)}
                  {#if shared && firstState}
                    <Status
                      tone={firstState === "installed" ? "ready" : firstState === "unindexed" ? "needs_fix" : "neutral"}
                    >
                      {t.status[firstState]}
                    </Status>
                  {:else}
                    <div class="build-states">
                      {#each row.builds as item (item.buildKey)}
                        <Status
                          tone={item.state === "installed"
                            ? "ready"
                            : item.state === "unindexed"
                              ? "needs_fix"
                              : "neutral"}
                        >
                          {item.buildLabel} · {t.status[item.state]}
                        </Status>
                      {/each}
                    </div>
                  {/if}
                {:else}
                  <Status
                    tone={row.state === "installed" ? "ready" : row.state === "unindexed" ? "needs_fix" : "neutral"}
                  >
                    {t.status[row.state === "installed" || row.state === "unindexed" ? row.state : "missing"]}
                  </Status>
                {/if}
              </td>
              <td data-actions data-empty={actionEmpty || undefined}>
                <div class="inventory-row-actions">
                  {#if row.activeJob}
                    {@const activeJob = row.activeJob}
                    <button
                      class="utility-button"
                      type="button"
                      disabled={store.disconnected || !!activeJob.cancel_requested || !!stopping}
                      onclick={() => stopTransfer(activeJob)}
                    >
                      {j.stop}
                    </button>
                  {:else if row.kind === "bootstrap"}
                    {#if row.state !== "installed"}
                      <a class="utility-button" href="/next/setup">{settingsText.updateInSetup}</a>
                    {:else}
                      <span class="action-empty">—</span>
                    {/if}
                  {:else if row.kind === "managed"}
                    {@const present = row.builds.some((item) => item.state !== "missing")}
                    <button
                      type="button"
                      class="utility-button"
                      disabled={!canDownload || busy}
                      aria-label={r.install(row.name)}
                      onclick={() =>
                        review({
                          kind: "resource",
                          id: row.resourceId,
                          label: row.name,
                          options: row.buildKey ? { build: row.buildKey } : undefined,
                        })}
                    >
                      {message("next.references.installAction")}
                    </button>
                    {#if row.scope === "multi"}
                      {#each row.builds as item (item.buildKey)}
                        {#if item.state !== "missing"}
                          <ResourceAction
                            action="verify"
                            copy={r}
                            label={`${row.name} · ${item.buildLabel}`}
                            buttonLabel={`${message("next.references.verifyAction")} ${item.buildLabel}`}
                            selection={{
                              resource: row.resourceId,
                              expected: library,
                              options: { build: item.buildKey },
                            }}
                            {changed}
                          />
                        {/if}
                      {/each}
                      {#if canRemove && present}
                        <ResourceAction
                          action="remove"
                          copy={r}
                          label={row.name}
                          buttonLabel={message("next.references.removeAction")}
                          selection={{ resource: row.resourceId, expected: library }}
                          {changed}
                        />
                      {/if}
                    {:else}
                      {#if present}
                        <ResourceAction
                          action="verify"
                          copy={r}
                          label={row.name}
                          buttonLabel={message("next.references.verifyAction")}
                          selection={{
                            resource: row.resourceId,
                            expected: library,
                            options: row.buildKey ? { build: row.buildKey } : undefined,
                          }}
                          {changed}
                        />
                      {/if}
                      {#if canRemove && present}
                        <ResourceAction
                          action="remove"
                          copy={r}
                          label={row.name}
                          buttonLabel={message("next.references.removeAction")}
                          selection={{
                            resource: row.resourceId,
                            expected: library,
                            options: row.buildKey ? { build: row.buildKey } : undefined,
                          }}
                          {changed}
                        />
                      {/if}
                    {/if}
                  {:else if row.kind === "ancestry"}
                    {#if row.state === "missing"}
                      <button
                        type="button"
                        class="utility-button"
                        disabled={!canDownload || busy}
                        aria-label={r.install(row.name)}
                        onclick={() => review({ kind: "ancestry", id: "hgdp1kg-v1", label: row.name })}
                      >
                        {message("next.references.installAction")}
                      </button>
                    {:else}
                      <span class="action-empty">—</span>
                    {/if}
                  {:else if row.kind === "vep"}
                    {#if row.manageable}
                      <details class="vep-inline">
                        <summary>{t.manageVep}</summary>
                        <div class="vep-panel">
                          <VepCache cache={row.cache} copy={r} {canDownload} {canRemove} {busy} {review} {changed} />
                        </div>
                      </details>
                    {:else}
                      <span class="action-empty">—</span>
                    {/if}
                  {:else}
                    <small class="action-empty">{t.annotationManage}</small>
                  {/if}
                </div>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if !rows.length}
    <p role="status">{t.noMatches}</p>
  {/if}

  <div class="table-footnotes">
    <p class="utility-caption">{t.annotationNote}</p>
    {#if inventory.status.managedResources && !canRemove}
      <p class="utility-caption">{r.removalDisabled}</p>
    {/if}
    <details class="utility-disclosure">
      <summary id="offline-viewer-data">{t.offlineViewerData}</summary>
      <div class="viewer-data" role="region" aria-labelledby="offline-viewer-data">
        <p>{t.viewerDataIntro}</p>
        <p>
          <strong>{t.geneSpans}</strong> <code>downloads/genes_hg19.tsv</code>
          {t.or} <code>downloads/genes_hg38.tsv</code>.
          {t.downloadWith} <code>wgsextract ref gene-map</code>.
        </p>
        <p>
          <strong>{t.cytobands}</strong> <code>downloads/cytobands_hg19.tsv</code>
          {t.or} <code>downloads/cytobands_hg38.tsv</code>.
          {t.downloadWith} <code>wgsextract ref cytobands --build hg38 --download</code>. {t.cytobandBuild}
        </p>
        <p>{t.viewerDataPrivacy}</p>
      </div>
    </details>
  </div>
</section>

<style>
  .table-section {
    margin-block-start: var(--sp-2);
  }
  .row-meta {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 400;
    margin-top: 2px;
  }
  .build-states {
    display: grid;
    gap: 4px;
  }
  .action-empty {
    color: var(--c-text-3);
    font-size: var(--fs-xs);
  }
  .vep-inline {
    inline-size: 100%;
  }
  .vep-inline > summary {
    cursor: pointer;
    color: var(--c-primary);
    font-weight: 600;
    font-size: var(--fs-sm);
  }
  .vep-inline > summary:hover {
    text-decoration: underline;
  }
  .vep-panel {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--c-border);
  }
  .table-footnotes {
    margin-block-start: var(--sp-3);
  }
  .viewer-data {
    margin-top: 8px;
  }
  .viewer-data p {
    margin: 0 0 8px;
    font-size: var(--fs-sm);
    overflow-wrap: anywhere;
  }
</style>
