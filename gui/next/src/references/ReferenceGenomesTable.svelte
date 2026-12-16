<script lang="ts">
  import SortableHeader from "../components/SortableHeader.svelte";
  import Status from "../components/Status.svelte";
  import TableControls from "../components/TableControls.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "../components/table-sort.ts";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j } from "../jobs/text.ts";
  import { activeLocale, message } from "../locale.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { text } from "../strings.ts";
  import type { CatalogGenome, Inventory, ReferenceAligner, ReferenceCheck } from "./api.ts";
  import {
    filterGenomeRows,
    sortGenomeRows,
    type GenomeFilter,
    type GenomeRow,
    type GenomeSortColumn,
  } from "./genome-rows.ts";
  import { referenceIndexes, usedBy, type UnmatchedReference } from "./model.ts";
  import RowTransferProgress from "./RowTransferProgress.svelte";
  import { referenceSize, referenceText as t } from "./strings.ts";

  let {
    inventory,
    rows,
    unmatched,
    store,
    canDownload,
    downloadsActive,
    reviewing,
    loadError,
    checkDisabled,
    removeDisabled,
    stopping,
    requested,
    reviewGenome,
    check,
    confirm,
    stopTransfer,
  }: {
    inventory: Inventory;
    rows: GenomeRow[];
    unmatched: UnmatchedReference[];
    store: JobsStore;
    canDownload: boolean;
    downloadsActive: boolean;
    reviewing: boolean;
    loadError: boolean;
    checkDisabled: boolean;
    removeDisabled: boolean;
    stopping?: string;
    requested: string | null;
    reviewGenome: (row: CatalogGenome, partial: boolean) => void;
    check: (file: string, action: ReferenceCheck, aligner?: ReferenceAligner) => void;
    confirm: (row: CatalogGenome) => void;
    stopTransfer: (job: Job) => void;
  } = $props();

  let filter = $state<GenomeFilter>("all");
  let query = $state("");
  let sort = $state<TableSort<GenomeSortColumn> | null>(null);
  let aligners = $state<Record<string, ReferenceAligner>>({});
  let table = $state<HTMLTableElement>();

  const filtered = $derived(filterGenomeRows(rows, filter, query));
  const visible = $derived(sortGenomeRows(filtered, sort, activeLocale()));
  const filtering = $derived(filter !== "all" || query.trim().length > 0);
  const sortColumns = $derived<ReadonlyArray<SortOption<GenomeSortColumn>>>([
    { id: "name", label: t.name },
    { id: "size", label: t.size },
    { id: "state", label: t.state },
  ]);
  const neededCount = $derived(rows.filter((row) => Boolean(row.needed)).length);
  const genomesOnDisk = $derived(
    inventory.status.referenceGenomeLibrary.exists ?? inventory.folders?.state === "ready"
  );
  const installedBytes = $derived(
    inventory.status.genomes.every(({ sizeBytes }) => sizeBytes != null)
      ? inventory.status.genomes.reduce((sum, { sizeBytes }) => sum + (sizeBytes ?? 0), 0)
      : undefined
  );

  function toggleSort(column: GenomeSortColumn) {
    sort = nextTableSort(sort, column);
  }

  function setSort(next: TableSort<GenomeSortColumn> | null) {
    sort = next;
  }

  function clearFilters() {
    filter = "all";
    query = "";
  }

  $effect(() => {
    const target = requested && table?.querySelector<HTMLElement>("[data-requested]");
    if (target) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "center", inline: "nearest" });
    }
  });
</script>

<section class="table-section" aria-label={text.referenceGenomes}>
  <TableControls
    bind:query
    searchLabel={t.searchGenomes}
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
          {#if neededCount > 0}
            <option value="needed">{t.filterNeeded} ({neededCount})</option>
          {/if}
          <option value="not-installed">{t.filterNotInstalled}</option>
        </select>
      </label>
    {/snippet}
    {#snippet trailing()}
      {#if genomesOnDisk}
        <span class="storage-summary">
          {installedBytes == null ? t.installedUnknownSize : t.installedSize(referenceSize(installedBytes))}
        </span>
      {/if}
    {/snippet}
  </TableControls>

  {#if visible.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
    <div class="sheet table-scroll" tabindex="0" role="region" aria-label={text.referenceGenomes}>
      <table bind:this={table} class="data-table inventory-table" aria-label={text.referenceGenomes}>
        <thead>
          <tr>
            <SortableHeader column="name" label={t.name} {sort} onSort={toggleSort} />
            <SortableHeader column="size" label={t.size} align="end" {sort} onSort={toggleSort} />
            <SortableHeader column="state" label={t.state} {sort} onSort={toggleSort} />
            <th scope="col" class="actions-col">{t.action}</th>
          </tr>
        </thead>
        <tbody>
          {#each visible as row (row.file)}
            {@const missing = row.state === "missing" || row.state === "incomplete" || row.state === "unknown"}
            {@const partial = row.state === "incomplete"}
            {@const downloadLabel = partial
              ? t.resume
              : row.downloadBytes
                ? t.downloadSize(referenceSize(row.downloadBytes))
                : t.download}
            {@const canRemoveRow = Boolean(
              inventory.removalAllowed && row.catalog?.removal_token && !row.local?.configured && !row.local?.indexing
            )}
            {@const hasSecondary = Boolean((row.local && !row.local.indexing) || canRemoveRow)}
            <tr data-requested={row.requested || undefined} tabindex={row.requested ? -1 : undefined}>
              <th scope="row" aria-label={row.name}>
                <div class="inventory-row-title">
                  <span>{row.name}</span>
                  {#if row.build}<span class="tag">{row.build}</span>{/if}
                  {#if row.catalog?.y_par_masked === true}<span class="tag" data-kind="plain">{t.yParMasked}</span>{/if}
                  {#if row.catalog?.y_par_masked === false}<span class="tag" data-kind="plain">
                      {t.yParUnmasked}
                    </span>{/if}
                  {#if row.local?.configured}<span class="tag" data-kind="plain">{t.configured}</span>{/if}
                </div>
                {#if row.description}<p class="row-desc">{row.description}</p>{/if}
                {#if row.needed}
                  {@const uses = row.needed.uses}
                  <div class="need-badge" data-missing={missing || undefined}>
                    {#if uses.length === 1}
                      <span>{usedBy(uses, missing)}</span>
                    {:else}
                      <details class="need-details">
                        <summary>{usedBy(uses, missing)}</summary>
                        <ul aria-label={t.showFiles}>
                          {#each uses as use (use.file.id)}
                            <li>{use.file.name}{use.person ? ` · ${use.person}` : ""}</li>
                          {/each}
                        </ul>
                      </details>
                    {/if}
                    {#if missing && uses.some(({ file }) => file.tag.toLowerCase() === "cram")}
                      <small>{t.matchingCram}</small>
                    {/if}
                  </div>
                {/if}
                {#if row.catalog}
                  <details class="row-details">
                    <summary>{t.details}</summary>
                    <small class="detail-line">{row.file}</small>
                    <small class="detail-line">
                      {[row.catalog.code, row.catalog.tag, row.catalog.source].filter(Boolean).join(" · ")}
                    </small>
                    {#if row.catalog.sn_count != null}
                      <small class="detail-line">{t.contigs(row.catalog.sn_count)}</small>
                    {/if}
                  </details>
                {/if}
              </th>
              <td class="num" data-label={t.size}>
                {#if row.diskBytes}
                  {referenceSize(row.diskBytes)}
                {:else if row.downloadBytes}
                  {referenceSize(row.downloadBytes)}
                {:else if row.catalog}
                  {t.sizeUnknown}
                {:else}
                  —
                {/if}
              </td>
              <td class="state-col" class:has-transfer={Boolean(row.activeJob)} data-label={t.state}>
                {#if row.activeJob}
                  <RowTransferProgress job={row.activeJob} name={row.name} {store} />
                {:else}
                  <Status
                    tone={row.state === "installed"
                      ? "ready"
                      : row.state === "unindexed" || row.state === "incomplete"
                        ? "needs_fix"
                        : "neutral"}
                  >
                    {t.status[row.state === "downloading" ? "missing" : row.state]}
                  </Status>
                  {#if row.local}
                    <small class="index-summary">{referenceIndexes(row.local)}</small>
                    {#if row.local.indexing}<small class="index-summary">{t.indexing}</small>{/if}
                  {/if}
                {/if}
              </td>
              <td data-actions>
                <div class="ref-action-stack">
                  {#if row.activeJob}
                    {@const activeJob = row.activeJob}
                    <div class="action-primary">
                      <button
                        class="utility-button"
                        type="button"
                        disabled={store.disconnected || !!activeJob.cancel_requested || !!stopping}
                        onclick={() => stopTransfer(activeJob)}
                      >
                        {j.stop}
                      </button>
                    </div>
                  {:else}
                    {#if row.catalog && !row.local && missing}
                      {@const catalogRow = row.catalog}
                      <div class="action-primary">
                        {#if canDownload && row.supportedDownload}
                          {#if partial && downloadsActive}
                            <a class="utility-button" href="/next/jobs" title={t.partialActive}>{t.jobs}</a>
                          {:else}
                            <button
                              class="utility-button"
                              type="button"
                              disabled={reviewing || loadError}
                              aria-label={t.downloadFor(downloadLabel, row.name)}
                              onclick={() => reviewGenome(catalogRow, partial)}
                            >
                              {partial ? t.resume : t.download}
                            </button>
                          {/if}
                        {:else if inventory.downloadsAvailable && !row.supportedDownload}
                          <small class="action-note">{t.nonHttp}</small>
                        {/if}
                      </div>
                    {/if}
                    {#if row.local && !row.local.indexing}
                      <div class="action-primary">
                        <span class="index-control">
                          <select aria-label={t.aligner(row.name)} bind:value={aligners[row.file]}>
                            <option value="bwa">{message("next.ui.references.references.bwa")}</option>
                            <option value="bwa-mem2">{message("next.ui.references.references.bwa-mem2")}</option>
                          </select>
                          <button
                            class="utility-button"
                            type="button"
                            disabled={checkDisabled}
                            aria-label={t.index(row.name)}
                            onclick={() => check(row.file, "index", aligners[row.file] ?? "bwa")}
                          >
                            {message("next.references.indexAction")}
                          </button>
                        </span>
                      </div>
                    {/if}
                    {#if hasSecondary}
                      <div class="action-secondary">
                        {#if row.local && !row.local.indexing}
                          <button
                            class="action-quiet"
                            type="button"
                            disabled={checkDisabled}
                            aria-label={t.verify(row.name)}
                            onclick={() => check(row.file, "verify")}
                          >
                            {message("next.references.verifyAction")}
                          </button>
                          <button
                            class="action-quiet"
                            type="button"
                            disabled={checkDisabled}
                            aria-label={t.countNs(row.name)}
                            onclick={() => check(row.file, "count-ns")}
                          >
                            {message("next.references.countNsAction")}
                          </button>
                        {/if}
                        {#if canRemoveRow && row.catalog}
                          {@const removable = row.catalog}
                          <button
                            type="button"
                            class="action-quiet action-danger"
                            disabled={removeDisabled}
                            aria-label={t.remove(row.name)}
                            onclick={() => confirm(removable)}
                          >
                            {message("next.references.removeAction")}
                          </button>
                        {/if}
                      </div>
                    {/if}
                  {/if}
                </div>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if !rows.length}
    <p>{t.empty}</p>
  {/if}

  {#if unmatched.length}
    <section class="unmatched-panel" aria-labelledby="unmatched-references">
      <h2 id="unmatched-references">{t.unmatchedTitle}</h2>
      <ul class="sheet sheet-rows unmatched-list">
        {#each unmatched as { key, person, build, reference, uses } (key)}
          <li class="sheet-row">
            <div class="sheet-row-main">
              <strong>{person ?? t.unassigned}</strong>
              <span class="tag">{t.buildLabel[build] ?? (build || t.unknownBuild)}</span>
              <p class="unmatched-files">
                {uses.map(({ file }) => file.name).join(" · ")}{reference ? ` · ${t.reportedReference(reference)}` : ""}
              </p>
            </div>
            <Status>{t.exactUnknown}</Status>
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  <div class="table-footnotes">
    <p class="utility-caption">{inventory.downloadsAvailable ? t.catalogNote : t.upgrade}</p>
    {#if inventory.status.referenceLibrary.exists}
      <p class="utility-caption">{inventory.removalAllowed ? t.removalEnabled : t.removalDisabled}</p>
    {/if}
    <div class="ref-basics">
      <p class="utility-caption">
        {t.builds}
        <a href="/next/learn/reference">{t.learnReference}</a>
      </p>
      <p class="utility-caption">
        <TermLink mode="tooltip" term="reference" definition={t.coordinateMap} /><span
          class="term-sep"
          aria-hidden="true"
        >
          ·
        </span><TermLink mode="tooltip" term="build" /><span class="term-sep" aria-hidden="true">·</span><TermLink
          mode="tooltip"
          term="liftover"
        />
      </p>
    </div>
  </div>
</section>

<style>
  .table-section {
    margin-block-start: var(--sp-2);
  }
  .storage-summary {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .row-desc {
    margin: 3px 0 0;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 400;
  }
  .need-badge {
    margin-top: 5px;
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .need-badge[data-missing] {
    color: var(--c-warn);
    font-weight: 550;
  }
  .need-badge small {
    display: block;
    color: var(--c-text-2);
    font-weight: 400;
    margin-top: 2px;
  }
  .need-details ul {
    margin: 4px 0 0;
    padding-inline-start: 1.3em;
  }
  .row-details {
    margin-top: 4px;
    font-size: var(--fs-xs);
    color: var(--c-text-3);
  }
  .row-details summary,
  .need-details summary {
    cursor: pointer;
  }
  .detail-line,
  .index-summary,
  .action-note {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 400;
    margin-top: 2px;
  }
  [data-requested] {
    background: var(--c-surface-2);
    outline: 1px solid var(--c-primary);
    outline-offset: -1px;
  }
  .index-control {
    display: inline-flex;
    flex-wrap: nowrap;
    align-items: center;
    gap: 4px;
  }
  @media (min-width: 721px) {
    .num,
    .state-col:not(.has-transfer),
    td[data-actions] {
      width: 1%;
    }
    td[data-actions] {
      min-inline-size: 14rem;
    }
    .state-col:not(.has-transfer) :global(.status) {
      white-space: nowrap;
    }
    .state-col.has-transfer {
      min-inline-size: 16ch;
    }
  }
  @media (max-width: 720px) {
    .index-control {
      flex-wrap: wrap;
    }
  }
  .unmatched-panel {
    margin-block-start: var(--section-gap);
  }
  .unmatched-panel h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  .unmatched-list {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .unmatched-list .sheet-row {
    flex-wrap: wrap;
    align-items: flex-start;
  }
  .unmatched-list .sheet-row-main {
    flex: 1 1 14rem;
  }
  .unmatched-files {
    margin: 3px 0 0;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .table-footnotes {
    margin-block-start: var(--sp-3);
  }
  .ref-basics {
    border-top: 1px solid var(--c-border);
    padding-block: 8px;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .ref-basics a {
    color: var(--c-primary);
  }
</style>
