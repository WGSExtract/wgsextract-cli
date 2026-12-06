<script lang="ts">
  import Status from "../components/Status.svelte";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { text } from "../strings.ts";
  import { canRemoveReferenceResource, type DownloadSelection, type Inventory } from "./api.ts";
  import { filterDataRows, type DataFilter, type DataRow } from "./data-rows.ts";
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

  let filter = $state<DataFilter>("all");
  let query = $state("");

  const r = $derived(resourceText());
  const library = $derived(inventory.status.referenceLibrary.path);
  const canRemove = $derived(canRemoveReferenceResource(inventory));
  const canDownload = $derived(inventory.downloadsAvailable === true);
  const visible = $derived(filterDataRows(rows, filter, query));
</script>

<section class="table-section" aria-label={text.references}>
  <div class="inventory-toolbar">
    <div class="inventory-controls">
      <label class="inventory-filter">
        <span>{t.filterStatus}</span>
        <select bind:value={filter}>
          <option value="all">{t.filterAll}</option>
          <option value="installed">{t.filterInstalled}</option>
          <option value="not-installed">{t.filterNotInstalled}</option>
          <option value="viewer">{t.filterViewer}</option>
        </select>
      </label>
      <input
        type="search"
        class="inventory-search"
        bind:value={query}
        placeholder={t.searchData}
        aria-label={t.searchData}
      />
    </div>
  </div>

  {#if visible.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
    <div class="sheet table-scroll" tabindex="0" role="region" aria-label={text.references}>
      <table class="data-table inventory-table" aria-label={text.references}>
        <thead>
          <tr>
            <th scope="col">{t.name}</th>
            <th scope="col">{t.build}</th>
            <th scope="col" class="num">{t.size}</th>
            <th scope="col">{t.state}</th>
            <th scope="col">{t.action}</th>
          </tr>
        </thead>
        <tbody>
          {#each visible as row (row.id)}
            {@const actionEmpty = !row.activeJob && row.kind === "vep" && !row.manageable}
            <tr>
              <th scope="row" aria-label={row.name}>
                <div class="inventory-row-title">
                  <span>{row.name}</span>
                  {#if row.kind === "bootstrap" && row.required}
                    <span class="tag">{r.requiredTag}</span>
                  {/if}
                  {#if row.viewer}<span class="tag" data-kind="plain">{t.viewerTag}</span>{/if}
                </div>
                {#if row.kind === "bootstrap"}
                  <small class="row-meta">{row.detail}</small>
                {/if}
                {#if row.purpose}
                  <small class="row-meta">{row.purpose}</small>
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
                {#if row.source || row.license || row.version || row.note || (row.kind === "managed" && row.scopeNote)}
                  <details class="row-details">
                    <summary>{t.details}</summary>
                    {#if row.version}
                      <small class="detail-line"><strong>{r.metaVersion}:</strong> {row.version}</small>
                    {/if}
                    {#if row.source}
                      <small class="detail-line"><strong>{r.metaSource}:</strong> {row.source}</small>
                    {/if}
                    {#if row.license}
                      <small class="detail-line"><strong>{r.metaLicense}:</strong> {row.license}</small>
                    {/if}
                    {#if row.diskBytes}
                      <small class="detail-line">
                        <strong>{r.metaInstalledSize}:</strong>
                        {referenceSize(row.diskBytes)}
                      </small>
                    {/if}
                    {#if row.estimatedSize}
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
                  </details>
                {/if}
              </th>
              <td data-label={t.build}>{row.build}</td>
              <td class="num" data-label={t.size}>
                {#if row.diskBytes}
                  {referenceSize(row.diskBytes)}
                {:else if row.estimatedSize}
                  {row.estimatedSize}
                {:else}
                  —
                {/if}
              </td>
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
                <DataRowActions
                  {row}
                  {library}
                  {canDownload}
                  {canRemove}
                  {busy}
                  {stopping}
                  {store}
                  copy={r}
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
  {:else}
    <p role="status">{t.noMatches}</p>
  {/if}

  <div class="table-footnotes">
    <p class="utility-caption">{t.annotationNote}</p>
    {#if (inventory.status.managedResources || Object.keys(inventory.status.annotations ?? {}).length > 0) && !canRemove}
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
  .row-details {
    margin-top: 4px;
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .row-details summary {
    cursor: pointer;
    color: var(--c-primary);
    font-weight: 500;
  }
  .detail-line {
    display: block;
    margin-top: 2px;
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  .build-states {
    display: grid;
    gap: 4px;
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
