<script lang="ts">
  import { Check } from "@lucide/svelte";
  import ActionMenu from "../components/ActionMenu.svelte";
  import SortableHeader from "../components/SortableHeader.svelte";
  import Status from "../components/Status.svelte";
  import TableControls from "../components/TableControls.svelte";
  import { nextTableSort, type SortOption, type TableSort } from "../components/table-sort.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j } from "../jobs/text.ts";
  import { activeLocale, message } from "../locale.ts";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { isAlignment, personHref } from "../routes/library/model.ts";
  import { text } from "../strings.ts";
  import { toolTaskHref } from "../tasks/routes.ts";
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

  const id = $props.id();
  const { remote } = desktopLocation();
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
      scrollIntoScrollParent(target, { block: "center" });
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
                  <span class="row-name">{row.catalog ? row.build || row.name : row.name}</span>
                </div>
                {#if row.catalog}
                  <div class="row-model">
                    {[
                      row.name,
                      row.catalog.y_par_masked === true
                        ? t.yParMasked
                        : row.catalog.y_par_masked === false
                          ? t.yParUnmasked
                          : "",
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </div>
                {/if}
                <details class="row-details">
                  <summary>{t.details}</summary>
                  <div class="row-details-body">
                    {#if row.summary}<small class="detail-line">{row.summary}</small>{/if}
                    {#if row.catalogDescription}<small class="detail-line">{row.catalogDescription}</small>{/if}
                    <small class="detail-line"><code>{row.file}</code></small>
                    {#if row.catalog}
                      <small class="detail-line">
                        {[row.catalog.code, row.catalog.tag, row.catalog.source].filter(Boolean).join(" · ")}
                      </small>
                      {#if row.catalog.sn_count != null}<small class="detail-line">
                          {t.contigs(row.catalog.sn_count)}
                        </small>{/if}
                    {/if}
                    {#if row.local}
                      <small class="detail-line">{referenceIndexes(row.local)}</small>
                    {/if}
                  </div>
                </details>
                {#if row.local?.configured}<small class="detail-line">{t.configured}</small>{/if}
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
              </th>
              <td class="num" data-label={t.size}>
                {#if row.diskBytes}
                  {referenceSize(row.diskBytes)}
                {:else if row.downloadBytes}
                  {referenceSize(row.downloadBytes)}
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
                    {#if hasSecondary}
                      <ActionMenu label={t.actionsFor(row.name)} iconOnly>
                        {#snippet children(close: () => void)}
                          {#if row.local && !row.local.indexing}
                            <div
                              class="aligner-group"
                              role="group"
                              aria-labelledby={`${id}-${encodeURIComponent(row.file)}-aligner`}
                            >
                              <span id={`${id}-${encodeURIComponent(row.file)}-aligner`} class="menu-group-label">
                                {t.aligner(row.name)}
                              </span>
                              <button
                                type="button"
                                role="menuitemradio"
                                aria-checked={(aligners[row.file] ?? "bwa") === "bwa"}
                                onclick={() => (aligners[row.file] = "bwa")}
                              >
                                <span class="aligner-check" aria-hidden="true">
                                  {#if (aligners[row.file] ?? "bwa") === "bwa"}<Check
                                      size={16}
                                      aria-hidden="true"
                                    />{/if}
                                </span>
                                {message("next.ui.references.references.bwa")}
                              </button>
                              <button
                                type="button"
                                role="menuitemradio"
                                aria-checked={aligners[row.file] === "bwa-mem2"}
                                onclick={() => (aligners[row.file] = "bwa-mem2")}
                              >
                                <span class="aligner-check" aria-hidden="true">
                                  {#if aligners[row.file] === "bwa-mem2"}<Check size={16} aria-hidden="true" />{/if}
                                </span>
                                {message("next.ui.references.references.bwa-mem2")}
                              </button>
                            </div>
                            <button
                              type="button"
                              role="menuitem"
                              disabled={checkDisabled}
                              aria-label={t.index(row.name)}
                              onclick={() => {
                                close();
                                check(row.file, "index", aligners[row.file] ?? "bwa");
                              }}
                            >
                              {message("next.references.indexAction")}
                            </button>
                            <button
                              type="button"
                              role="menuitem"
                              disabled={checkDisabled}
                              aria-label={t.verify(row.name)}
                              onclick={() => {
                                close();
                                check(row.file, "verify");
                              }}
                            >
                              {message("next.references.verifyAction")}
                            </button>
                            <button
                              type="button"
                              role="menuitem"
                              disabled={checkDisabled}
                              aria-label={t.countNs(row.name)}
                              onclick={() => {
                                close();
                                check(row.file, "count-ns");
                              }}
                            >
                              {message("next.references.countNsAction")}
                            </button>
                          {/if}
                          {#if canRemoveRow && row.catalog}
                            {@const removable = row.catalog}
                            <button
                              type="button"
                              role="menuitem"
                              class="file-overflow-danger"
                              disabled={removeDisabled}
                              aria-label={t.remove(row.name)}
                              onclick={() => {
                                close();
                                confirm(removable);
                              }}
                            >
                              {message("next.references.removeAction")}
                            </button>
                          {/if}
                        {/snippet}
                      </ActionMenu>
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
        {#each unmatched as { key, person, personRef, build, reference, uses } (key)}
          {@const file = uses[0]?.file}
          {@const alignmentFile = file && isAlignment(file) ? file : undefined}
          {@const isCram = file?.tag.toLowerCase() === "cram"}
          {@const visibleReference = reference && !remote() ? reference : undefined}
          {@const hint = isCram
            ? t.unmatchedCramHint
            : !alignmentFile
              ? t.unmatchedVariantHint
              : visibleReference
                ? t.unmatchedReportedHint
                : t.unmatchedGenericHint}
          <li class="sheet-row">
            <div class="sheet-row-main">
              <div class="unmatched-head">
                {#if personRef}
                  <a class="unmatched-person" href={personHref(personRef)}>{person}</a>
                {:else}
                  <strong>{t.unassigned}</strong>
                {/if}
                <span class="tag">{t.buildLabel[build] ?? (build || t.unknownBuild)}</span>
              </div>
              <p class="unmatched-files">
                {uses.map(({ file: item }) => item.name).join(" · ")}{visibleReference
                  ? ` · ${t.reportedReference(visibleReference)}`
                  : ""}
              </p>
              <p class="unmatched-hint">{hint}</p>
            </div>
            <div class="unmatched-aside">
              <Status tone="needs_fix">{t.exactUnknown}</Status>
              {#if !remote()}
                <div class="unmatched-actions">
                  {#if alignmentFile}
                    <a
                      class="ui-button"
                      data-size="small"
                      href={toolTaskHref("file-info", { person: personRef, file: alignmentFile, op: "inspect/build" })}
                    >
                      {t.identifyReference}
                    </a>
                    <a
                      class="ui-button"
                      data-size="small"
                      href={toolTaskHref("realign", { person: personRef, file: alignmentFile })}
                    >
                      {t.realignAction}
                    </a>
                  {:else if file}
                    <a
                      class="ui-button"
                      data-size="small"
                      href={toolTaskHref("file-info", { person: personRef, file, op: "inspect" })}
                    >
                      {t.inspectFile}
                    </a>
                  {/if}
                </div>
              {/if}
            </div>
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  <div class="table-footnotes">
    <div class="footnote-notes">
      <p class="utility-caption">{inventory.downloadsAvailable ? t.catalogNote : t.upgrade}</p>
      {#if inventory.status.referenceLibrary.exists}
        <p class="utility-caption">{inventory.removalAllowed ? t.removalEnabled : t.removalDisabled}</p>
      {/if}
    </div>
    <div class="ref-basics">
      <p class="utility-caption">
        <a href="/next/learn/reference">{t.learnReference}</a>
      </p>
      <p class="utility-caption ref-terms">
        <TermLink mode="tooltip" term="reference" definition={t.coordinateMap} /><span
          class="term-sep"
          aria-hidden="true"
        >
          ·
        </span><TermLink mode="tooltip" term="build" definition={t.builds} /><span class="term-sep" aria-hidden="true">
          ·
        </span><TermLink mode="tooltip" term="liftover" />
      </p>
    </div>
  </div>
</section>

<style>
  .aligner-group {
    display: flex;
    flex-direction: column;
  }
  .aligner-group button {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .menu-group-label {
    text-align: start;
    padding: 6px 10px;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
  .aligner-check {
    display: inline-flex;
    inline-size: 16px;
    block-size: 16px;
    flex: none;
  }
  .table-section {
    margin-block-start: var(--sp-2);
  }
  .storage-summary {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .row-name {
    color: var(--c-text);
    font-weight: 600;
  }
  .row-model {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-weight: 400;
    margin-block: 2px;
  }
  .need-badge {
    margin-top: 4px;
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
    font-size: var(--fs-xs);
    color: var(--c-text-3);
  }
  .row-details[open] {
    flex: 1 0 100%;
    margin-top: 2px;
  }
  .row-details summary,
  .need-details summary {
    cursor: pointer;
    color: var(--c-primary);
    font-weight: 500;
  }
  .row-details-body {
    margin-top: 4px;
    padding-inline-start: 10px;
    border-inline-start: 2px solid var(--c-border);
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
  .detail-line code {
    font-size: inherit;
    overflow-wrap: anywhere;
  }
  [data-requested] {
    background: var(--c-surface-2);
    outline: 1px solid var(--c-primary);
    outline-offset: -1px;
  }
  @media (min-width: 721px) {
    .num,
    .state-col:not(.has-transfer),
    td[data-actions] {
      width: 1%;
    }
    td[data-actions] {
      min-inline-size: 4rem;
    }
    .state-col:not(.has-transfer) :global(.status) {
      white-space: nowrap;
    }
    .state-col.has-transfer {
      min-inline-size: 16ch;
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
    gap: 10px 16px;
  }
  .unmatched-list .sheet-row-main {
    flex: 1 1 18rem;
  }
  .unmatched-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .unmatched-person {
    font-weight: 600;
    color: var(--c-primary);
    text-decoration: none;
  }
  .unmatched-person:hover {
    text-decoration: underline;
  }
  .unmatched-files {
    margin: 3px 0 0;
    color: var(--c-text);
    font-size: var(--fs-sm);
    max-width: none;
  }
  .unmatched-hint {
    margin: 3px 0 0;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    max-width: none;
  }
  .unmatched-aside {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 8px;
    flex: none;
  }
  .unmatched-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 6px;
  }
  @media (max-width: 720px) {
    .unmatched-aside {
      align-items: flex-start;
    }
    .unmatched-actions {
      justify-content: flex-start;
    }
  }
  .table-footnotes {
    display: grid;
    gap: 8px;
    margin-block-start: var(--sp-3);
    padding: 12px 16px;
  }
  .footnote-notes {
    display: grid;
    gap: 4px;
  }
  .table-footnotes p {
    max-width: none;
    max-inline-size: none;
    margin: 0;
    font-size: var(--fs-xs);
    line-height: 1.45;
  }
  .ref-basics {
    display: grid;
    gap: 4px;
    border-top: 1px solid var(--c-border);
    padding-top: 8px;
    color: var(--c-text-2);
  }
  .ref-basics a {
    color: var(--c-primary);
  }
</style>
