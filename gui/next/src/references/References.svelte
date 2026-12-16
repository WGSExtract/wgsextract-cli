<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import StateLoading from "../components/StateLoading.svelte";
  import DownloadConsent from "../jobs/DownloadConsent.svelte";
  import { active, jobMayHaveStarted, JobRequestError, type Job, type JobsApi } from "../jobs/api.ts";
  import { jobTitle } from "../jobs/details.ts";
  import type { DownloadConsent as Disclosure } from "../jobs/consent.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j } from "../jobs/text.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { text } from "../strings.ts";
  import {
    cachedReferences,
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
  import { buildDataRows } from "./data-rows.ts";
  import Datasets from "./Datasets.svelte";
  import { buildGenomeRows } from "./genome-rows.ts";
  import { namedReference, referenceAttempt, referenceCatalog, referenceUsage, unmatchedReferences } from "./model.ts";
  import ReferenceDataTable from "./ReferenceDataTable.svelte";
  import ReferenceGenomesTable from "./ReferenceGenomesTable.svelte";
  import ReferenceHeader from "./ReferenceHeader.svelte";
  import ReferenceTransfers from "./ReferenceTransfers.svelte";
  import type { ReferenceSection } from "./routes.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    demo,
    section,
    people,
    unassigned,
    downloadsActive,
    requested,
    revision,
    store,
    jobsApi,
  }: {
    demo: boolean;
    section: ReferenceSection;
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
  let queuedForce = false;
  let revisionBaselineSet = false;
  let lastSeenRevision = "";
  let inventory = $state<Inventory | undefined>(
    untrack(() => (demo || section === "examples" ? undefined : cachedReferences()))
  );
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
  let stopping = $state<string>();
  let stopTarget = $state<Job>();
  let stopError = $state(false);
  let confirmDialog: HTMLDialogElement;
  let stopDialog = $state<HTMLDialogElement>();

  const examples = $derived(section === "examples");
  const byFile = $derived(referenceCatalog(inventory?.listing.genomes ?? []));
  const local = $derived(new Map(inventory?.status.genomes.map((row) => [row.name, row]) ?? []));
  const needed = $derived(referenceUsage(people, unassigned, inventory?.listing.genomes ?? [], local));
  const unmatched = $derived(unmatchedReferences(people, unassigned, needed, inventory?.listing.genomes ?? [], local));
  const genomeRows = $derived(inventory ? buildGenomeRows(inventory, needed, store.snapshot, requested) : []);
  const dataRows = $derived(inventory ? buildDataRows(inventory, store.snapshot) : []);
  const inlineTransferIds = $derived(
    new Set(
      (section === "genomes" ? genomeRows : section === "data" ? dataRows : [])
        .map((row) => row.activeJob?.id)
        .filter((id): id is string => Boolean(id))
    )
  );
  const canDownload = $derived(
    Boolean(
      inventory?.downloadsAvailable &&
      inventory.status.referenceLibrary.exists &&
      inventory.status.referenceGenomeLibrary.available &&
      (inventory.folders?.state ?? "ready") === "ready"
    )
  );
  const resourceRevision = $derived(
    store.snapshot
      .filter(
        (job) =>
          job.status === "succeeded" &&
          /^(?:ref\/(?!status$|library-list$)|vep\/|library\/examples$)/.test(job.op) &&
          (job.op !== "library/examples" ||
            job.lane === "download" ||
            job.destructive === true ||
            job.kind === "job" ||
            job.recipe_selector === "download" ||
            job.recipe_selector === "test-genome-install" ||
            job.recipe_selector === "test-genome-delete")
      )
      .map(({ id }) => id)
      .sort()
      .join(",")
  );
  const pageTitle = $derived(
    section === "genomes" ? text.referenceGenomes : section === "data" ? text.references : t.examples
  );
  const pageIntro = $derived(
    section === "genomes" ? t.genomesIntro : section === "data" ? t.dataIntro : t.examplesIntro
  );

  onMount(() => {
    if (!demo) {
      if (examples) void loadExamples();
      else void load(false);
    }
    return () => controller.abort();
  });

  $effect(() => {
    if (demo || store.updated === undefined) return;
    const combined = `${revision}|${resourceRevision}`;
    if (!revisionBaselineSet) {
      revisionBaselineSet = true;
      lastSeenRevision = combined;
      return;
    }
    if (combined !== lastSeenRevision) {
      lastSeenRevision = combined;
      untrack(() => {
        if (examples) void loadExamples();
        else void load(true);
      });
    }
  });

  function resourceChanged() {
    void store.refresh();
    if (examples) void loadExamples();
    else void load(true);
  }

  async function load(force = false) {
    if (loading) {
      reloadQueued = true;
      queuedForce = queuedForce || force;
      return;
    }
    loading = true;
    loadError = false;
    try {
      inventory = await readReferences(controller.signal, force ? { force: true } : undefined);
    } catch {
      if (!controller.signal.aborted) loadError = true;
    } finally {
      loading = false;
      if (reloadQueued && !controller.signal.aborted) {
        const nextForce = queuedForce;
        reloadQueued = false;
        queuedForce = false;
        void load(nextForce);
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
        else if (result.kind === "uncertain") actionError = t.startUncertain;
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
      await load(true);
      if (controller.signal.aborted || loading || loadError || byFile.get(row.file)?.status !== "incomplete") return;
    }
    return review(item, undefined, previous?.started && previous.status !== "succeeded" ? previous : undefined);
  }

  async function createFolders() {
    if (!inventory?.folders?.canCreate || creating) return;
    creating = true;
    folderError = false;
    folderStatus = "";
    try {
      await createReferenceFolders(inventory.folders.missing, controller.signal);
      folderStatus = t.createdFolders;
      await load(true);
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
      if (!controller.signal.aborted) await load(true);
      removing = false;
    }
  }

  async function askStop(job: Job) {
    stopTarget = job;
    stopError = false;
    await tick();
    stopDialog?.showModal();
  }

  async function confirmStop(job: Job) {
    stopDialog?.close();
    if (store.disconnected || job.cancel_requested) return;
    stopping = job.id;
    stopError = false;
    try {
      await jobsApi.cancel(job.id);
      await store.refresh();
    } catch {
      stopError = true;
    } finally {
      stopping = undefined;
    }
  }
</script>

<ReferenceHeader
  {section}
  title={pageTitle}
  intro={pageIntro}
  {demo}
  {inventory}
  {folderStatus}
  {folderError}
  {creating}
  {loading}
  {createFolders}
>
  {#snippet actions()}
    {#if examples}
      <a class="ui-button" href="/next/references/data">{t.backToReferences}</a>
    {:else}
      {#if section === "data"}
        <a class="ui-button" href="/next/references/examples">{t.examplesLink}</a>
      {/if}
      <button type="button" class="ui-button" disabled={loading || removing} onclick={() => void load(true)}>
        {t.refresh}
      </button>
    {/if}
  {/snippet}
</ReferenceHeader>

{#if demo}
  <p>{t.demo}</p>
{:else}
  {#if loadError}<p role="alert">{t.unavailable}</p>{/if}
  {#if removing}<p role="status">{t.removing}</p>{/if}
  {#if removalStatus}<p role="status">{removalStatus}</p>{/if}
  {#if removalError}<p role="alert">{removalError}</p>{/if}
  {#if stopError}<p role="alert">{t.stopFailed}</p>{/if}
  {#if actionStatus}
    <p role="status" class="note">
      {actionStatus}
      <a href={checkJob ? jobHref(checkJob) : "/next/jobs"}>{checkJob ? t.result : t.jobs}</a>
    </p>
  {/if}
  {#if actionError}<p role="alert" class="note">{actionError} <a href="/next/jobs">{t.jobs}</a></p>{/if}

  <ReferenceTransfers
    {store}
    {jobsApi}
    {section}
    library={inventory?.status.referenceLibrary.path}
    excludeIds={inlineTransferIds}
  />

  {#if examples}
    {#if examplesError}
      <p role="alert" class="note">{t.examplesUnavailable}</p>
      <button class="utility-button" type="button" onclick={loadExamples}>{t.refresh}</button>
    {:else if exampleCatalog}
      <Datasets catalog={exampleCatalog} busy={reviewing} {review} changed={resourceChanged} />
    {:else}
      <p role="status">{t.loadingExamples}</p>
    {/if}
  {:else if inventory}
    {#if section === "genomes"}
      <ReferenceGenomesTable
        {inventory}
        rows={genomeRows}
        {unmatched}
        {store}
        {canDownload}
        {downloadsActive}
        {reviewing}
        {loadError}
        checkDisabled={working || loadError}
        removeDisabled={loading || removing || loadError}
        {stopping}
        {requested}
        {reviewGenome}
        {check}
        {confirm}
        stopTransfer={askStop}
      />
    {:else if inventory.status.referenceLibrary.exists}
      <ReferenceDataTable
        {inventory}
        rows={dataRows}
        {store}
        busy={reviewing}
        {stopping}
        {review}
        changed={resourceChanged}
        stopTransfer={askStop}
      />
    {/if}
  {:else if loading}
    <StateLoading label={t.loading} />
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

<dialog class="job-dialog" bind:this={stopDialog} aria-label={t.stopTransfer}>
  {#if stopTarget}
    {@const job = stopTarget}
    <h2>{t.stopTransfer}</h2>
    <p>{job.reference_download?.code ?? jobTitle(job)}</p>
    <div class="job-row job-dialog-actions">
      <button type="button" class="job-button" onclick={() => stopDialog?.close()}>{j.keepRunning}</button>
      <button
        type="button"
        class="job-button job-danger"
        disabled={store.disconnected}
        onclick={() => confirmStop(job)}
      >
        {j.confirmStop}
      </button>
    </div>
  {/if}
</dialog>

<style>
  .note {
    margin-block: 8px;
  }
  .note a {
    color: var(--c-primary);
  }
  .danger {
    color: var(--c-danger);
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
</style>
