<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import Status from "../components/Status.svelte";
  import DownloadConsent from "../jobs/DownloadConsent.svelte";
  import { active, jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "../jobs/api.ts";
  import type { DownloadConsent as Disclosure } from "../jobs/consent.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { text } from "../strings.ts";
  import {
    checkReference,
    createReferenceFolders,
    downloadReference,
    readExamples,
    readReferences,
    ReferenceRequestError,
    removeReference,
    type CatalogGenome,
    type DatasetInventory,
    type DownloadSelection,
    type Inventory,
    type ReferenceAligner,
    type ReferenceCheck,
  } from "./api.ts";
  import Datasets from "./Datasets.svelte";
  import NeededReferences from "./NeededReferences.svelte";
  import OfflineViewerData from "./OfflineViewerData.svelte";
  import ReferenceChecks from "./ReferenceChecks.svelte";
  import ReferenceLocations from "./ReferenceLocations.svelte";
  import ReferenceResources from "./ReferenceResources.svelte";
  import ReferenceTransfers from "./ReferenceTransfers.svelte";
  import {
    namedReference,
    referenceAttempt,
    referenceBuild,
    referenceCatalog,
    referenceUsage,
    transferSizes,
    unmatchedReferences,
  } from "./model.ts";
  import { referenceSize, referenceText as t } from "./strings.ts";
  let {
    demo,
    examples,
    people,
    unassigned,
    downloadsActive,
    requested,
    revision,
    store,
    jobsApi,
  }: {
    demo: boolean;
    examples: boolean;
    people: Person[];
    unassigned: GenomeFile[];
    downloadsActive: boolean;
    requested: string | null;
    revision: string;
    store: JobsStore;
    jobsApi: JobsApi;
  } = $props();
  const controller = new AbortController();
  let reloadQueued = false;
  let inventory = $state<Inventory>();
  let loading = $state(false);
  let loadError = $state(false);
  let removalStatus = $state("");
  let removalError = $state("");
  let removing = $state(false);
  let selected = $state<CatalogGenome>();
  let exampleCatalog = $state<DatasetInventory>();
  let examplesError = $state(false);
  let reviewing = $state(false);
  let disclosure = $state<Disclosure>();
  let transfer = $state<DownloadSelection>();
  let retry = $state<Job>();
  let working = $state(false);
  let actionStatus = $state("");
  let checkJob = $state<string>();
  let actionError = $state("");
  let folderStatus = $state("");
  let folderError = $state(false);
  let creating = $state(false);
  let catalogExpanded = $state(false);
  let annotationsExpanded = $state(false);
  let confirmDialog: HTMLDialogElement;
  const byFile = $derived(referenceCatalog(inventory?.listing.genomes ?? []));
  const catalog = $derived([...byFile.values()]);
  const local = $derived(new Map(inventory?.status.genomes.map((row) => [row.name, row]) ?? []));
  const needed = $derived(referenceUsage(people, unassigned, inventory?.listing.genomes ?? [], local));
  const unmatched = $derived(unmatchedReferences(people, unassigned, needed));
  const neededFiles = $derived(new Set(needed.map(({ file }) => file)));
  const missing = $derived(
    catalog
      .filter(
        (row) =>
          !neededFiles.has(row.file) && !local.has(row.file) && (row.status === "missing" || row.status === "unknown")
      )
      .sort((a, b) => catalogPriority(a.code) - catalogPriority(b.code))
  );
  const featuredCount = 5;
  const estimates = $derived(transferSizes(inventory?.listing.genomes ?? []));
  const canDownload = $derived(
    inventory?.downloadsAvailable &&
      inventory.status.referenceLibrary.exists &&
      inventory.status.referenceGenomeLibrary.available &&
      (inventory.folders?.state ?? "ready") === "ready"
  );
  const unsupportedSources = $derived(
    new Set(
      inventory?.listing.genomes
        .filter((row) => row.url && !/^https?:\/\//i.test(row.url))
        .map((row) => row.code.toUpperCase())
    )
  );
  const annotations = $derived(
    Object.entries(inventory?.status.annotations ?? {}).map(([resource, builds]) => ({
      id: resource,
      name: t.labels[resource] ?? resource,
      builds: Object.entries(builds).map(([build, item]) => ({
        build: t.buildLabel[build] ?? build,
        state: item.installed ? ("installed" as const) : item.file ? ("unindexed" as const) : ("missing" as const),
      })),
    }))
  );
  const primaryAnnotations = $derived(annotations.filter(({ id }) => id === "clinvar" || id === "gnomad"));
  const extraAnnotations = $derived(annotations.filter(({ id }) => id !== "clinvar" && id !== "gnomad"));
  const resourceRevision = $derived(
    store.snapshot
      .filter(
        (job) =>
          job.status === "succeeded" &&
          /^(?:ref\/(?!status$|library-list$)|vep\/|example-genome\/download$)/.test(job.op)
      )
      .map(({ id }) => id)
      .sort()
      .join(",")
  );
  function catalogPriority(code: string) {
    if (code.toUpperCase() === requested?.toUpperCase()) return -1;
    const position = ["T2Tv20", "hs38DH", "hg38", "hg19", "hs37"].indexOf(code);
    return position < 0 ? featuredCount : position;
  }

  onMount(() => {
    return () => controller.abort();
  });
  $effect(() => {
    // Successful jobs drive a fresh local inventory, including Jobs resumes.
    void revision;
    void resourceRevision;
    if (!demo && !examples) untrack(() => void load());
    if (examples && !demo) untrack(() => void loadExamples());
  });

  function resourceChanged() {
    void store.refresh();
    if (examples) void loadExamples();
    else void load();
  }

  async function load() {
    if (loading) {
      reloadQueued = true;
      return;
    }
    loading = true;
    loadError = false;
    try {
      inventory = await readReferences(controller.signal);
    } catch {
      if (!controller.signal.aborted) loadError = true;
    } finally {
      loading = false;
      if (reloadQueued && !controller.signal.aborted) {
        reloadQueued = false;
        void load();
      }
    }
  }

  async function loadExamples() {
    examplesError = false;
    try {
      exampleCatalog = await readExamples(controller.signal);
    } catch {
      if (!controller.signal.aborted) examplesError = true;
    }
  }

  function dismiss() {
    if (reviewing) return;
    disclosure = undefined;
    transfer = undefined;
    retry = undefined;
  }

  async function review(item: DownloadSelection, approval?: string, previous?: Job) {
    if (reviewing) return;
    const reservation =
      previous && !store.disconnected && !store.snapshot.some((job) => job.rerun_of === previous.id)
        ? store.reserveRerun(previous.id)
        : undefined;
    if (previous && !reservation) {
      disclosure = undefined;
      actionError = t.partialActive;
      return;
    }
    reviewing = true;
    actionStatus = actionError = "";
    transfer = item;
    retry = previous;
    try {
      if (previous && reservation) {
        const job = await jobsApi.rerun(previous.id, true, approval);
        if (!job.id || job.rerun_of !== previous.id) throw new Error("Missing resume receipt");
        reservation.markAccepted(job.id);
        disclosure = undefined;
        actionStatus = t.started;
        void store.refresh();
        return;
      }
      const result = await downloadReference(item, approval, controller.signal);
      if (result.kind === "review") {
        disclosure = result.consent;
      } else {
        disclosure = undefined;
        if (result.kind === "started") actionStatus = t.started;
        else actionError = t.startUncertain;
        void store.refresh();
      }
    } catch (error) {
      if (previous && error instanceof JobRequestError && error.consent) {
        disclosure = error.consent;
        return;
      }
      disclosure = undefined;
      const uncertain =
        approval &&
        (previous ? jobMayHaveStarted(error) : !(error instanceof ReferenceRequestError && error.status < 500));
      if (uncertain) {
        reservation?.markUncertain();
        void store.refresh();
      }
      if (!controller.signal.aborted) {
        actionError = uncertain
          ? t.startUncertain
          : error instanceof ReferenceRequestError && error.status < 500
            ? error.message
            : approval
              ? t.startRefused
              : t.reviewFailed;
      }
    } finally {
      reservation?.release();
      reviewing = false;
    }
  }

  async function reviewGenome(row: CatalogGenome, partial: boolean) {
    const item = { kind: "reference" as const, id: row.code, label: namedReference(row) };
    if (!partial) return review(item);
    if (reviewing || !inventory) return;
    const library = inventory.status.referenceLibrary.path;
    reviewing = true;
    actionStatus = actionError = "";
    await store.refresh();
    reviewing = false;
    if (controller.signal.aborted) return;
    if (store.disconnected) {
      actionError = t.reviewFailed;
      return;
    }
    const previous = referenceAttempt(store.snapshot, library, row.code);
    if (previous && active(previous)) {
      actionError = t.partialActive;
      return;
    }
    if (previous?.status === "succeeded") {
      await load();
      if (controller.signal.aborted || loading || loadError || byFile.get(row.file)?.status !== "incomplete") return;
    }
    return review(item, undefined, previous?.started && previous.status !== "succeeded" ? previous : undefined);
  }

  function transferSupported(row: CatalogGenome) {
    return !unsupportedSources.has(row.code.toUpperCase());
  }
  async function createFolders() {
    if (!inventory?.folders?.canCreate || creating) return;
    creating = true;
    folderError = false;
    folderStatus = "";
    try {
      await createReferenceFolders(inventory.folders.missing, controller.signal);
      folderStatus = t.createdFolders;
      await load();
    } catch {
      if (!controller.signal.aborted) folderError = true;
    } finally {
      creating = false;
    }
  }

  async function check(file: string, action: ReferenceCheck, aligner?: ReferenceAligner) {
    working = true;
    checkJob = undefined;
    actionStatus = actionError = "";
    try {
      checkJob = await checkReference(file, action, controller.signal, aligner);
      actionStatus = t.started;
      void store.refresh();
    } catch {
      if (!controller.signal.aborted) actionError = t.checkFailed;
    } finally {
      working = false;
    }
  }

  async function confirm(row: CatalogGenome) {
    removalStatus = removalError = "";
    selected = row;
    await tick();
    confirmDialog.showModal();
  }

  async function remove() {
    if (!selected?.removal_token || !inventory || removing) return;
    removing = true;
    const { code } = selected;
    const name = namedReference(selected);
    confirmDialog.close();
    try {
      await removeReference(inventory.status.referenceLibrary.path, code, selected.removal_token, controller.signal);
      removalStatus = t.removed(name);
    } catch (error) {
      if (!controller.signal.aborted) {
        removalError = error instanceof ReferenceRequestError && error.status === 409 ? t.inUse : t.removeFailed;
      }
    } finally {
      if (!controller.signal.aborted) await load();
      removing = false;
    }
  }
</script>

{#snippet downloadAction(row: CatalogGenome, partial: boolean, sizeShown = false)}
  {@const bytes = estimates.get(row.code.toUpperCase())}
  {@const label = partial ? t.resume : bytes ? t.downloadSize(referenceSize(bytes)) : t.download}
  {#if canDownload && transferSupported(row)}
    {#if partial && downloadsActive}
      <a class="utility-button" href="#jobs" title={t.partialActive}>{t.jobs}</a>
    {:else}
      <button
        class="utility-button"
        type="button"
        disabled={reviewing || loadError}
        aria-label={t.downloadFor(label, namedReference(row))}
        onclick={() => reviewGenome(row, partial)}
      >
        {sizeShown ? t.download : label}
      </button>
    {/if}
  {:else if inventory?.downloadsAvailable && !transferSupported(row)}
    <small>{t.nonHttp}</small>
  {/if}
{/snippet}

{#snippet catalogIdentity(row: CatalogGenome)}
  <small class="catalog-fact">{row.file}</small>
  <small class="catalog-fact">{[row.code, row.tag, row.source].filter(Boolean).join(" · ")}</small>
  {#if row.sn_count != null}<small class="catalog-fact">{t.contigs(row.sn_count)}</small>{/if}
{/snippet}

{#snippet annotationRow(row: (typeof annotations)[number])}
  {@const state = row.builds[0]?.state}
  {@const shared = state && row.builds.every((item) => item.state === state)}
  <li class="sheet-row">
    <div class="sheet-row-main">
      <strong>{row.name}</strong>
      <div class="annotation-builds">
        {#each row.builds as item (item.build)}
          <span>{item.build}{shared ? "" : ` · ${t.status[item.state]}`}</span>
        {/each}
      </div>
    </div>
    {#if shared}<Status tone={state === "installed" ? "ready" : state === "unindexed" ? "needs_fix" : "neutral"}>
        {t.status[state]}
      </Status>{/if}
  </li>
{/snippet}

<div class="heading">
  <div>
    <h1>{examples ? t.examples : text.references}</h1>
    <p>{examples ? t.examplesIntro : t.intro}</p>
    {#if !demo}<p class="utility-caption">{t.offline}</p>{/if}
  </div>
  {#if !demo}
    <div class="ref-actions">
      {#if examples}
        <a class="ui-button" href="#references">{t.backToReferences}</a>
      {:else}
        <a class="ui-button" href="#references/examples">{t.examplesLink}</a>
        <button type="button" class="ui-button" data-kind="quiet" disabled={loading || removing} onclick={load}>
          {t.refresh}
        </button>
      {/if}
    </div>
  {/if}
</div>
{#if !examples}
  <details class="ref-basics">
    <summary>{t.basics}</summary>
    <p>{t.coordinateMap}</p>
    <p>{t.builds}</p>
    <p><a href="#learn/reference">{t.learnReference}</a></p>
  </details>
{/if}

{#if demo}
  <p>{t.demo}</p>
{:else}
  {#if loading}<p role="status">{t.loading}</p>{/if}
  {#if loadError}<p role="alert">{t.unavailable}</p>{/if}
  {#if removing}<p role="status">{t.removing}</p>{/if}
  {#if removalStatus}<p role="status">{removalStatus}</p>{/if}
  {#if removalError}<p role="alert">{removalError}</p>{/if}
  {#if actionStatus}<p role="status" class="note">
      {actionStatus}
      <a href={checkJob ? jobHref(checkJob) : "#jobs"}>{checkJob ? t.result : t.jobs}</a>
    </p>{/if}
  {#if actionError}<p role="alert" class="note">{actionError} <a href="#jobs">{t.jobs}</a></p>{/if}
  <ReferenceTransfers {store} {jobsApi} {examples} library={inventory?.status.referenceLibrary.path} />
  {#if examples}
    {#if examplesError}
      <p role="alert" class="note">{t.examplesUnavailable}</p>
      <button class="utility-button" type="button" onclick={loadExamples}>{t.refresh}</button>
    {:else if exampleCatalog}
      <Datasets catalog={exampleCatalog} busy={reviewing} {review} changed={resourceChanged} />
    {:else}<p role="status">{t.loadingExamples}</p>{/if}
  {:else if inventory}
    {#if folderStatus}<p role="status">{folderStatus}</p>{/if}
    {#if folderError}<p role="alert">{t.folderError}</p>{/if}
    {#if inventory.folders && inventory.folders.state !== "ready"}
      <div class="sheet folder-notice">
        <strong>{inventory.folders.state === "setup" ? t.notSetUp : t.disconnected}</strong>
        {#if inventory.folders.canCreate}<p>{t.setupHelp}</p>{/if}
        <ul>
          {#each inventory.folders.missingLabels ?? inventory.folders.missing as folder (folder)}<li>
              <code>{folder}</code>
            </li>{/each}
        </ul>
        <div class="ref-actions">
          {#if inventory.folders.canCreate}<button
              class="utility-button"
              type="button"
              disabled={creating || loading}
              onclick={createFolders}
            >
              {t.createFolders}
            </button>{/if}
        </div>
      </div>
    {:else if !inventory.status.referenceGenomeLibrary.available}
      <p class="notice">{t.disconnected}</p>
    {:else if !inventory.status.referenceLibrary.exists}
      <p class="notice">{t.annotationsDisconnected}</p>
    {/if}
    <NeededReferences {needed} {unmatched} {local} action={downloadAction} />
    {#if inventory.status.referenceGenomeLibrary.available}
      <ReferenceChecks
        {inventory}
        catalog={byFile}
        {local}
        {neededFiles}
        checkDisabled={working || loadError}
        removeDisabled={loading || removing || loadError}
        {check}
        {confirm}
        identity={catalogIdentity}
        resume={downloadAction}
      />
    {/if}
    {#if missing.length}
      <section aria-labelledby="reference-catalog">
        <h2 id="reference-catalog">{t.catalog}</h2>
        <p class="utility-caption">{inventory.downloadsAvailable ? t.catalogNote : t.upgrade}</p>
        <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
        <div class="sheet table-scroll" tabindex="0" role="region" aria-labelledby="reference-catalog">
          <table class="data-table" aria-labelledby="reference-catalog">
            <thead>
              <tr>
                <th scope="col">{t.catalogName}</th><th scope="col">{t.build}</th><th scope="col">{t.goodFor}</th>
                <th scope="col" class="num">{t.downloadColumn}</th><th scope="col">
                  <span class="visually-hidden">{t.action}</span>
                </th>
              </tr>
            </thead>
            <tbody id="other-reference-rows">
              {#each catalogExpanded ? missing : missing.slice(0, featuredCount) as row (row.file)}
                {@const bytes = estimates.get(row.code.toUpperCase())}
                <tr>
                  <th scope="row" aria-label={namedReference(row)}>
                    <details>
                      <summary>{namedReference(row)}</summary>
                      {@render catalogIdentity(row)}
                    </details>
                  </th>
                  <td>
                    {referenceBuild(row) || "—"}
                  </td>
                  <td class="catalog-use">{t.referenceUses[row.code] ?? row.description ?? t.noCatalogContext}</td>
                  <td class="num">{bytes ? referenceSize(bytes) : t.sizeUnknown}</td>
                  <td class="catalog-action">{@render downloadAction(row, false, true)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if missing.length > featuredCount}
          <button
            type="button"
            class="ui-button inventory-more"
            data-kind="quiet"
            data-size="small"
            aria-controls="other-reference-rows"
            aria-expanded={catalogExpanded}
            onclick={() => {
              catalogExpanded = !catalogExpanded;
            }}
          >
            {catalogExpanded ? t.fewerReferences : t.moreReferences(missing.length - featuredCount)}
          </button>
        {/if}
      </section>
    {/if}
    {#if inventory.status.referenceLibrary.exists}
      <section class:has-management={!!inventory.status.managedResources} aria-labelledby="reference-annotations">
        <h2 id="reference-annotations">{t.annotations}</h2>
        <p class="utility-caption">{t.annotationNote} {t.annotationManage}</p>
        <ul class="sheet sheet-rows annotation-rows" id="annotation-inventory">
          {#each primaryAnnotations as row (row.id)}
            {@render annotationRow(row)}
          {/each}
          {#if !inventory.status.managedResources}<li class="sheet-row">
              <div class="sheet-row-main">
                <strong>{t.vep}</strong>
                {#if inventory.status.vepCache.versions.length}<small>
                    {inventory.status.vepCache.versions.join(" · ")}
                  </small>{/if}
              </div>
              <Status tone={inventory.status.vepCache.versions.length ? "ready" : "neutral"}>
                {inventory.status.vepCache.versions.length ? t.status.installed : t.status.missing}
              </Status>
            </li>{/if}
          {#if annotationsExpanded}{#each extraAnnotations as row (row.id)}{@render annotationRow(row)}{/each}{/if}
        </ul>
        {#if extraAnnotations.length}
          <button
            type="button"
            class="ui-button inventory-more"
            data-kind="quiet"
            data-size="small"
            aria-controls="annotation-inventory"
            aria-expanded={annotationsExpanded}
            onclick={() => {
              annotationsExpanded = !annotationsExpanded;
            }}
          >
            {annotationsExpanded ? t.fewerAnnotations : t.moreAnnotations}
          </button>
        {/if}
      </section>
      {#if inventory.status.managedResources}
        <ReferenceResources {inventory} busy={reviewing} {review} changed={resourceChanged} />
      {/if}
    {/if}
    <OfflineViewerData />
    <ReferenceLocations
      data={inventory.status.referenceLibrary.path}
      genomes={inventory.status.referenceGenomeLibrary.path}
    />
  {/if}
{/if}

{#if disclosure && transfer}
  {@const item = transfer}
  <DownloadConsent
    consent={disclosure}
    title={retry ? undefined : t.reviewTitle(item.label)}
    acceptLabel={retry ? undefined : t.startDownload}
    note={item.note}
    busy={reviewing}
    {dismiss}
    accept={(approval: string) => void review(item, approval, retry)}
  />
{/if}

<dialog bind:this={confirmDialog} aria-labelledby="remove-reference-title">
  {#if selected}
    <h2 id="remove-reference-title">{t.confirm(namedReference(selected))}</h2>
    <p>{t.genomeRemovalImpact}</p>
    <div class="dialog-actions">
      <button type="button" class="utility-button" onclick={() => confirmDialog.close()}>{t.keep}</button>
      <button type="button" class="utility-button danger" disabled={removing} onclick={remove}>
        {t.remove(namedReference(selected))}
      </button>
    </div>
  {/if}
</dialog>

<style>
  section {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  .catalog-fact,
  td small {
    display: block;
    color: var(--c-text-2);
    margin-top: 2px;
    font-weight: 400;
  }
  .ref-basics {
    border-top: 1px solid var(--c-border);
    padding-block: 9px;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .annotation-rows {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .has-management {
    margin-block-end: var(--sp-3);
  }
  .annotation-builds,
  .catalog-use {
    color: var(--c-text-2);
  }
  .annotation-builds {
    display: flex;
    flex-wrap: wrap;
    gap: 0 var(--sp-3);
    font-size: var(--fs-sm);
  }
  .catalog-action {
    text-align: end;
  }
  .inventory-more {
    margin-block: var(--sp-1);
  }
  summary {
    cursor: pointer;
  }
  .note {
    margin-block: 8px;
  }
  .note a {
    color: var(--c-primary);
  }
  .danger {
    color: var(--c-danger);
  }
  .ref-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-1);
  }
  .folder-notice {
    padding: 12px;
    overflow-wrap: anywhere;
  }
  .folder-notice p,
  .folder-notice ul {
    margin-block: 6px;
  }
  dialog {
    max-width: min(460px, calc(100vw - 32px));
    padding: 18px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r-lg);
    background: var(--c-surface);
    color: var(--c-text);
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 55%);
  }
  .dialog-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }
  @media (max-width: 720px) {
    .heading {
      flex-wrap: wrap;
    }
  }
</style>
