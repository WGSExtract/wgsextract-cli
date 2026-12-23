<script lang="ts">
  import SortableHeader from "../components/SortableHeader.svelte";
  import Status from "../components/Status.svelte";
  import TableControls from "../components/TableControls.svelte";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "../components/table-sort.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { activeLocale, message } from "../locale.ts";
  import { text } from "../strings.ts";
  import { disallowedUse } from "../use-type.ts";
  import { canRemoveReferenceResource, type DownloadSelection, type GnomadRelease, type Inventory } from "./api.ts";
  import {
    dataRowLicense,
    dataRowPolicyId,
    filterDataRows,
    sortDataRows,
    type DataFilter,
    type DataRow,
    type DataSortColumn,
  } from "./data-rows.ts";
  import DataRowActions from "./DataRowActions.svelte";
  import { resourceText } from "./resource-text.ts";
  import RowTransferProgress from "./RowTransferProgress.svelte";
  import { referenceSize, referenceText as t } from "./strings.ts";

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

  const { useType } = desktopLocation();
  let filter = $state<DataFilter>("all");
  let query = $state("");
  let sort = $state<TableSort<DataSortColumn> | null>(null);
  let selectedBuilds = $state<Record<string, "hg38" | "hg19">>({});
  let selectedReleases = $state<Record<string, GnomadRelease>>({});

  const r = $derived(resourceText());
  const library = $derived(inventory.status.referenceLibrary.path);
  const canRemove = $derived(canRemoveReferenceResource(inventory));
  const canDownload = $derived(inventory.downloadsAvailable === true);
  const filtered = $derived(filterDataRows(rows, filter, query));
  const visible = $derived(sortDataRows(filtered, sort, activeLocale()));
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const sortColumns = $derived<ReadonlyArray<SortOption<DataSortColumn>>>([
    { id: "name", label: t.name },
    { id: "build", label: t.build },
    { id: "size", label: t.size },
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
    compact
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
        <span>{t.state}</span>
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
            <SortableHeader column="size" label={t.size} align="end" {sort} onSort={toggleSort} />
            <SortableHeader column="state" label={t.state} {sort} onSort={toggleSort} />
            <th scope="col" class="actions-col">{t.action}</th>
          </tr>
        </thead>
        <tbody>
          {#each visible as row (row.id)}
            {@const actionEmpty = !row.activeJob && row.kind === "vep" && !row.manageable}
            {@const activeBuild =
              row.kind === "annotation" && row.mode === "build-select" ? (selectedBuilds[row.id] ?? "hg38") : undefined}
            {@const activeRelease =
              row.kind === "annotation" && row.mode === "release-select"
                ? (selectedReleases[row.id] ?? (row.installedRelease === "4.1" ? "4.1" : "2.1.1"))
                : undefined}
            {@const displayedBuilds =
              row.kind === "annotation" && activeRelease
                ? (row.releases?.[activeRelease] ?? [])
                : row.kind === "annotation" || row.kind === "managed"
                  ? row.builds
                  : []}
            {@const displayedLicense = dataRowLicense(row, activeRelease)}
            {@const restriction = disallowedUse(
              dataRowPolicyId(row, activeRelease, activeBuild),
              useType(),
              activeLocale()
            )}
            {@const hasDetails = Boolean(
              row.purpose ||
              row.source ||
              displayedLicense ||
              row.version ||
              row.note ||
              row.estimatedSize ||
              row.kind === "bootstrap" ||
              row.kind === "vep" ||
              row.kind === "annotation" ||
              (row.kind === "managed" && row.scopeNote)
            )}
            <tr>
              <th scope="row" aria-label={row.name}>
                <div class="inventory-row-title">
                  <span class="row-name">{row.kind === "managed" ? (row.displayName ?? row.name) : row.name}</span>
                  {#if (row.kind === "bootstrap" && row.required) || restriction?.status === "disallowed"}
                    <span class="row-pills">
                      {#if row.kind === "bootstrap" && row.required}
                        <span class="tag">{r.requiredTag}</span>
                      {/if}
                      {#if restriction?.status === "disallowed"}
                        <span class="tag" data-kind="plain">{message("next.policy.unavailableTag")}</span>
                      {/if}
                    </span>
                  {/if}
                </div>
                {#if row.purpose || hasDetails}
                  <div class="row-subline">
                    {#if hasDetails}
                      <details class="row-details">
                        <summary>{t.details}</summary>
                        <div class="row-details-body">
                          {#if row.purpose}<small class="detail-line">{row.purpose}</small>{/if}
                          {#if row.viewer}<small class="detail-line">{t.viewerTag}</small>{/if}
                          {#if row.kind === "bootstrap"}<small class="detail-line">{row.detail}</small>{/if}
                          {#if row.kind === "annotation" || (row.kind === "managed" && row.scope === "multi")}
                            {#each displayedBuilds as item (item.buildKey)}
                              <small class="detail-line">{item.buildLabel} · {t.status[item.state]}</small>
                            {/each}
                          {/if}
                          {#if row.kind === "vep" && row.cache.versions.length}
                            <small class="detail-line">
                              {row.cache.versions
                                .map((entry) =>
                                  row.cache.states?.[entry] ? `${entry} · ${r.state(row.cache.states[entry])}` : entry
                                )
                                .join(", ")}
                            </small>
                          {/if}
                          {#if row.version}
                            <small class="detail-line"><strong>{r.metaVersion}:</strong> {row.version}</small>
                          {/if}
                          {#if row.source}
                            <small class="detail-line"><strong>{r.metaSource}:</strong> {row.source}</small>
                          {/if}
                          {#if displayedLicense}
                            <small class="detail-line"><strong>{r.metaLicense}:</strong> {displayedLicense}</small>
                          {/if}
                          {#if row.diskBytes && row.estimatedSize}
                            <small class="detail-line">
                              <strong>{r.metaDownloadSize}:</strong>
                              {row.estimatedSize}
                            </small>
                          {/if}
                          {#if row.kind === "managed" && row.scopeNote}
                            <small class="detail-line">{row.scopeNote}</small>
                          {/if}
                          {#if row.note}
                            <small class="detail-line">{row.note}</small>
                          {/if}
                        </div>
                      </details>
                    {/if}
                  </div>
                {/if}
                {#if restriction}
                  <UseTypeNotice restrictions={[restriction]} compact />
                {/if}
              </th>
              <td class="build-cell" data-label={t.build}>
                <span class="build-label">{row.build.replaceAll(" / ", " · ")}</span>
              </td>
              <td class="num" data-label={t.size}>
                {#if row.diskBytes}
                  {referenceSize(row.diskBytes)}
                {:else if row.estimatedSize}
                  {row.estimatedSize}
                {/if}
              </td>
              <td class="state-col" class:has-transfer={Boolean(row.activeJob)} data-label={t.state}>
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
                  {@const states = displayedBuilds}
                  {@const selectedState = activeBuild
                    ? states.find((item) => item.buildKey === activeBuild)?.state
                    : undefined}
                  {@const state =
                    selectedState ??
                    (states.some((item) => item.state === "unindexed")
                      ? "unindexed"
                      : states.some((item) => item.state === "update")
                        ? "update"
                        : states.some((item) => item.state === "installed")
                          ? "installed"
                          : "missing")}
                  {@const mixed =
                    !selectedState && state === "installed" && states.some((item) => item.state !== "installed")}
                  <Status
                    tone={state === "installed"
                      ? "ready"
                      : state === "unindexed" || state === "update"
                        ? "needs_fix"
                        : "neutral"}
                  >
                    {mixed ? t.someInstalled : t.status[state]}
                  </Status>
                {:else}
                  <Status
                    tone={row.state === "installed"
                      ? "ready"
                      : row.state === "unindexed" || row.state === "update"
                        ? "needs_fix"
                        : "neutral"}
                  >
                    {t.status[row.state === "downloading" ? "missing" : row.state]}
                  </Status>
                {/if}
              </td>
              <td data-actions data-empty={actionEmpty || undefined}>
                <DataRowActions
                  {row}
                  {library}
                  {canDownload}
                  {canRemove}
                  {busy}
                  {stopping}
                  {store}
                  copy={r}
                  {restriction}
                  selectedBuild={activeBuild}
                  onSelectBuild={(next: "hg38" | "hg19") => {
                    selectedBuilds[row.id] = next;
                  }}
                  selectedRelease={activeRelease}
                  onSelectRelease={(next: GnomadRelease) => {
                    selectedReleases[row.id] = next;
                  }}
                  {review}
                  {changed}
                  {stopTransfer}
                />
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if !rows.length}
    <p role="status">{t.emptyData}</p>
  {/if}

  <div class="table-footnotes">
    <div class="footnote-notes">
      {#if (inventory.status.managedResources || Object.keys(inventory.status.annotations ?? {}).length > 0) && !canRemove}
        <p class="utility-caption">{r.removalDisabled}</p>
      {/if}
    </div>
    <details class="utility-disclosure">
      <summary id="offline-viewer-data">{t.offlineViewerData}</summary>
      <div class="viewer-data" role="region" aria-labelledby="offline-viewer-data">
        <p>{t.viewerDataIntro}</p>
        <p>
          <strong>{t.geneSpans}</strong> <code>downloads/genes_hg19.tsv</code>
          {t.or} <code>downloads/genes_hg38.tsv</code>.
          {t.downloadWith} <code>wgsextract data get gene-map</code>.
        </p>
        <p>
          <strong>{t.cytobands}</strong> <code>downloads/cytobands_hg19.tsv</code>
          {t.or} <code>downloads/cytobands_hg38.tsv</code>.
          {t.downloadWith} <code>wgsextract data get cytobands --build hg38</code>. {t.cytobandBuild}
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
  .row-name {
    color: var(--c-text);
    font-weight: 600;
  }
  .row-pills {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
  }
  .row-pills :global(.tag) {
    min-height: 18px;
    padding: 0 5px;
    font-size: 11px;
  }
  .row-subline {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px 10px;
    margin-top: 3px;
    font-size: var(--fs-xs);
    line-height: 1.35;
  }
  .row-details {
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .row-details[open] {
    flex: 1 0 100%;
    margin-top: 2px;
  }
  .row-details summary {
    cursor: pointer;
    color: var(--c-primary);
    font-weight: 500;
  }
  .row-details-body {
    margin-top: 4px;
    padding-inline-start: 10px;
    border-inline-start: 2px solid var(--c-border);
  }
  .detail-line {
    display: block;
    margin-top: 2px;
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  .build-label {
    white-space: nowrap;
  }
  @media (min-width: 721px) {
    .build-cell,
    .num,
    .state-col:not(.has-transfer),
    td[data-actions] {
      width: 1%;
    }
    td[data-actions] {
      min-inline-size: 4rem;
    }
    .build-cell,
    .state-col:not(.has-transfer) :global(.status) {
      white-space: nowrap;
    }
    .state-col.has-transfer {
      min-inline-size: 16ch;
    }
  }
  @media (max-width: 720px) {
    .build-label {
      white-space: normal;
    }
  }
  .table-footnotes {
    display: grid;
    gap: var(--sp-2);
    margin-block-start: var(--sp-3);
  }
  .footnote-notes {
    display: grid;
    gap: 4px;
  }
  .table-footnotes > .footnote-notes p {
    max-width: none;
    max-inline-size: none;
    margin: 0;
    font-size: var(--fs-xs);
    line-height: 1.45;
  }
  .table-footnotes .utility-disclosure {
    padding-block: 8px 0;
    font-size: var(--fs-xs);
  }
  .viewer-data {
    margin-top: 8px;
  }
  .viewer-data p {
    max-width: none;
    max-inline-size: none;
    margin: 0 0 6px;
    font-size: var(--fs-xs);
    line-height: 1.45;
    overflow-wrap: anywhere;
  }
  .viewer-data p:last-child {
    margin-bottom: 0;
  }
</style>
