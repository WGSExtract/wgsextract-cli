<script lang="ts">
  import { onDestroy, untrack } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import { message } from "../../locale.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import { Ellipsis, Hourglass, Plus, Wrench } from "@lucide/svelte";
  import Avatar from "../../components/Avatar.svelte";
  import ActionMenu from "../../components/ActionMenu.svelte";
  import { ancestrySource } from "../../guided/ancestry.ts";
  import { localPath } from "../../guided/operations.ts";
  import { fileOriginOps, guidedResultOps, useSavedResults } from "../../guided/saved-results.svelte.ts";
  import { active, type Job, type JobsApi } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { LibraryError, setFileOrigin, type LibraryAction } from "../../library-edit.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import {
    createLinkedTimeoutSignal,
    fetchPersonPhotoBlob,
    isHeicMediaType,
    MAX_PHOTO_BYTES,
    PHOTO_ACCEPT,
    photoCacheKey,
    removePersonPhoto,
    uploadPersonPhoto,
  } from "../../person-photo.ts";
  import { text } from "../../strings.ts";
  import { scrollIntoScrollParent } from "../../scroll-into-view.ts";
  import type { OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import JobProgress from "./JobProgress.svelte";
  import {
    addHref,
    buildName,
    copyIds,
    derivedFiles,
    fileIssue,
    isAlignment,
    isCfasta,
    isGeneratedFile,
    isHfasta,
    isVariant,
    toolFileHref,
  } from "./model.ts";
  import PersonAncestry from "./PersonAncestry.svelte";
  import PersonCoverage from "./PersonCoverage.svelte";
  import PersonJobFailure from "./PersonJobFailure.svelte";
  import PersonPhotoCropDialog from "./PersonPhotoCropDialog.svelte";
  import PersonResults from "./PersonResults.svelte";
  import PersonSex from "./PersonSex.svelte";
  import PersonSources from "./PersonSources.svelte";
  import PersonTasks from "./PersonTasks.svelte";
  import StorageBreakdown from "./StorageBreakdown.svelte";
  import { metaText, preferredAlignment, type LibraryManage } from "./metadata-text.ts";
  import { latestMicroarrayStatsJob, type MicroarrayStatsRowAction } from "./microarray-stats.ts";
  import { createPersonCalcRunner } from "./person-calc.svelte.ts";
  import { createPersonSex } from "./person-sex.svelte.ts";
  import { decodePhotoForCrop, isLikelySvgFile, type DecodedCropPhoto } from "./photo-crop.ts";
  import type { QuickFix } from "./repair-plan.ts";

  let {
    person,
    inventory,
    jobs: store,
    work,
    api,
    libraryEdit,
    review,
    refreshLibrary,
    onSubmitted,
    installed,
    historyRevision,
    openViewer,
    quickFix,
    libraryManage,
  }: {
    person: Person;
    inventory: GenomeFile[];
    jobs: JobsStore;
    work?: Job;
    api?: JobsApi;
    libraryEdit?: { version?: string; open: (action: LibraryAction) => void; changed: (feedback: string) => void };
    review: (files: GenomeFile[]) => void;
    refreshLibrary?: () => void;
    onSubmitted?: (id: string) => void;
    openViewer?: OpenViewer;
    installed: boolean;
    historyRevision: string;
    quickFix?: QuickFix;
    libraryManage?: LibraryManage;
  } = $props();
  const { remote } = desktopLocation();
  const edit = $derived(libraryEdit ? () => libraryEdit.open({ kind: "person", person }) : undefined);
  const sex = createPersonSex({
    person: () => person,
    canDetect: () => installed && !remote(),
    jobs: () => store,
    refreshLibrary: () => refreshLibrary?.(),
    onSubmitted: (id) => onSubmitted?.(id),
  });
  const unlist = $derived(
    libraryEdit ? (file: GenomeFile) => libraryEdit.open({ kind: "file", file, listed: false }) : undefined
  );
  const moveFile = $derived(
    libraryEdit ? (file: GenomeFile) => libraryEdit.open({ kind: "move", file, currentPersonId: person.id }) : undefined
  );
  const jobs = $derived(store.jobs);
  const copies = $derived(copyIds(person.files));
  const outputs = $derived(
    derivedFiles(person, inventory).filter((file) => {
      const job = file.job ? jobs.get(file.job) : undefined;
      return !copies.has(file.id) && file.status === "ready" && (!job || job.status === "succeeded");
    })
  );
  const outputIds = $derived(new Set(outputs.map(({ id }) => id)));
  // Keep alignments, calls, cFASTAs and hFASTAs available as inputs, even when they are also results.
  const files = $derived(
    person.files
      .filter(
        (file) => !outputIds.has(file.id) || isAlignment(file) || isVariant(file) || isCfasta(file) || isHfasta(file)
      )
      .sort(
        (left, right) =>
          Number(isGeneratedFile(left)) - Number(isGeneratedFile(right)) ||
          Number(right.tag === "RAW" && !fileIssue(right)) - Number(left.tag === "RAW" && !fileIssue(left))
      )
  );
  let hideGenerated = $state(false);
  let hideGeneratedInput = $state<HTMLInputElement>();
  let originBusy = $state(false);
  let originError = $state("");
  const generatedCount = $derived(files.filter(isGeneratedFile).length);
  const visibleFiles = $derived(hideGenerated ? files.filter((file) => !isGeneratedFile(file)) : files);
  $effect(() => {
    void person.id;
    originError = "";
  });
  async function handleToggleOrigin(file: GenomeFile) {
    if (!libraryEdit?.version || originBusy) return;
    originBusy = true;
    originError = "";
    try {
      await setFileOrigin(
        file.id,
        isGeneratedFile(file) ? "lab" : "generated",
        libraryEdit.version,
        AbortSignal.timeout(10_000)
      );
      libraryEdit.changed(message("next.files.originUpdated"));
    } catch (reason) {
      if (
        reason instanceof LibraryError &&
        (reason.code === "library_changed" || reason.code === "library_saved_refresh_required")
      ) {
        originError =
          reason.code === "library_saved_refresh_required" ? text.librarySavedRefreshRequired : text.libraryChanged;
        libraryEdit.changed(originError);
      } else {
        originError = text.libraryEditFailed;
      }
    } finally {
      originBusy = false;
    }
  }
  const savedSources = $derived(
    person.files.filter(
      (file) => file.status === "ready" && file.path && localPath(file.path) && ancestrySource(file.path)
    )
  );
  const sources = $derived(
    files.filter((file) => !file.compressed_copy_id && savedSources.includes(file) && !fileIssue(file))
  );
  const savedSourceRevision = $derived(
    person.files
      .filter((file) => file.path && localPath(file.path))
      .map((file) => `${file.id}:${file.generation ?? ""}:${file.status}:${file.size_gb}`)
      .sort()
      .join("|")
  );
  const personHistoryOps = new Set([...guidedResultOps, ...fileOriginOps]);
  const history = useSavedResults(
    () => (remote() ? [] : savedSources.flatMap(({ path }) => (path ? [path] : []))),
    () => `${historyRevision}|${savedSourceRevision}`,
    () => installed && !remote(),
    personHistoryOps
  );
  const calc = createPersonCalcRunner({
    person: () => person,
    jobs: () => store,
    onSubmitted: (id) => onSubmitted?.(id),
    onSucceeded: (op) => {
      if (op === "qc/coverage") refreshLibrary?.();
      else history.retry();
    },
  });
  const lookups = $derived(
    savedSources.flatMap((file) => (file.path ? [{ file, lookup: history.forSource(file.path) }] : []))
  );
  const saved = $derived(
    lookups
      .flatMap(({ file, lookup }) =>
        lookup.state === "ready"
          ? lookup.jobs.filter((job) => guidedResultOps.has(job.op)).map((job) => ({ file, job }))
          : []
      )
      .sort((a, b) => (b.job.finished ?? "").localeCompare(a.job.finished ?? ""))
  );
  const coverageResults = $derived.by(() => {
    const lookup = coverageFile?.path ? history.forSource(coverageFile.path) : undefined;
    return lookup?.state === "ready" ? lookup.jobs : [];
  });
  const kinds = $derived(new Set(files.map((file) => file.tag)));

  const fixes = $derived(files.filter(fileIssue));
  const realign = $derived(work?.op === "reads/realign" && active(work) ? work : undefined);
  const realignSource = $derived(realign && files.find((file) => file.active_job === realign.id));
  const verifiedOutputs = $derived(new Set(derivedFiles(person, person.files).map(({ id }) => id)));
  const alignments = $derived(
    sources.filter(
      (file) =>
        isAlignment(file) &&
        verifiedOutputs.has(file.id) &&
        file.job &&
        jobs.get(file.job)?.op === "reads/realign" &&
        jobs.get(file.job)?.status === "succeeded"
    )
  );
  const alignment = $derived(preferredAlignment(sources, alignments));
  const coverageFiles = $derived(
    files.filter((file) => isAlignment(file) && file.status !== "being_made" && file.status !== "online_only")
  );
  let coverageSelection = $state<{ person: string; file: string }>();
  let coverageHeading = $state<HTMLHeadingElement>();
  const usableCoverageFiles = $derived(coverageFiles.filter((file) => !fileIssue(file)));
  const coverageFile = $derived(
    (coverageSelection?.person === person.id && coverageFiles.find(({ id }) => id === coverageSelection?.file)) ||
      alignment ||
      usableCoverageFiles.find((file) => file.coverage) ||
      usableCoverageFiles.find((file) => file.depth != null) ||
      usableCoverageFiles[0] ||
      coverageFiles[0]
  );
  function selectCoverage(file: string) {
    coverageSelection = { person: person.id, file };
  }
  function showCoverage(file: string) {
    selectCoverage(file);
    coverageHeading?.focus({ preventScroll: true });
    scrollIntoScrollParent(coverageHeading, { block: "start" });
  }
  const microarrayRowAction = $derived.by((): MicroarrayStatsRowAction | undefined =>
    installed && !remote()
      ? {
          calc,
          api,
          scopeKey: (file: GenomeFile, owner?: Person) => `${owner?.id ?? person.id}:${file.id}`,
          origin: (owner?: Person) => ({ surface: "person", people: [owner?.name ?? person.name] }),
          expectedPersonId: (owner?: Person) => owner?.id ?? person.id,
          latestJob: (file: GenomeFile) => latestMicroarrayStatsJob(file, saved),
          onSubmitted,
        }
      : undefined
  );
  const olderAlignments = $derived(
    sources.filter((file) => (file.tag === "BAM" || file.tag === "CRAM") && buildName(file.build) === "GRCh37")
  );
  const realignHelp = $derived(!realign && !alignment && olderAlignments.length > 0);
  const readsOnly = $derived(files.length > 0 && files.every((file) => file.tag === "FASTQ"));
  interface PhotoCropSession {
    readonly id: number;
    readonly personId: string;
    readonly personName: string;
    readonly photo: DecodedCropPhoto;
    readonly avatarKey?: string;
    readonly opener?: HTMLElement;
  }

  let photoInput = $state<HTMLInputElement>();
  let personMenuTrigger = $state<HTMLElement>();
  const photoBusyByPerson = new SvelteMap<string, "upload" | "remove" | "load">();
  const photoBusy = $derived(photoBusyByPerson.get(person.id) ?? null);
  const photoStatus = $derived(
    photoBusy === "upload"
      ? message("next.personPhoto.uploading")
      : photoBusy === "load"
        ? message("next.personPhoto.loading")
        : photoBusy === "remove"
          ? message("next.personPhoto.removing")
          : ""
  );
  const busyStatus = $derived(
    [photoStatus, sex.busy ? message("next.ui.routes.personSex.determining-sample-sex") : ""].filter(Boolean).join(" ")
  );
  let photoError = $state("");
  let photoDecodeFailed = $state(false);
  let photoDisplayed = $state(false);
  let cropSession = $state<PhotoCropSession | null>(null);
  let mounted = true;
  let photoRequestGeneration = 0;
  let nextCropSessionId = 0;
  let activeLoadController: AbortController | null = null;
  const photoEditable = $derived(Boolean(edit) && !remote());
  const photoPersonId = $derived(person.id);
  const currentAvatarKey = $derived(person.avatar ? photoCacheKey(person.id, person.avatar) : null);
  const heicUndisplayable = $derived(photoDecodeFailed && isHeicMediaType(person.avatar?.media_type));
  const canAdjustPhoto = $derived(photoEditable && Boolean(person.avatar) && photoDisplayed);

  function closeCropSession(target?: PhotoCropSession) {
    if (target && cropSession?.id !== target.id) {
      target.photo.revoke();
      return;
    }
    const active = cropSession;
    cropSession = null;
    active?.photo.revoke();
  }

  onDestroy(() => {
    mounted = false;
    photoRequestGeneration += 1;
    activeLoadController?.abort();
    activeLoadController = null;
    closeCropSession();
  });

  $effect(() => {
    const currentId = photoPersonId;
    const editable = photoEditable;
    photoRequestGeneration += 1;
    activeLoadController?.abort();
    activeLoadController = null;
    photoError = "";
    untrack(() => {
      if (cropSession && (cropSession.personId !== currentId || !editable)) {
        closeCropSession();
      }
    });
  });

  $effect(() => {
    const liveKey = currentAvatarKey;
    untrack(() => {
      if (cropSession?.avatarKey && cropSession.avatarKey !== liveKey) {
        closeCropSession();
      }
    });
  });

  function photoErrorMessage(error: unknown, action: "upload" | "remove"): string {
    if (error instanceof LibraryError) {
      if (error.code === "photo_saved_not_selected") return message("next.personPhoto.savedNotSelected");
      if (error.status === 413 || error.code === "too_large") return message("next.personPhoto.tooLarge");
      if (error.status === 415 || error.code === "unsupported_media_type") {
        return message("next.personPhoto.unsupportedFormat");
      }
      if (error.status === 409 && error.code === "no_person_folder") return message("next.personPhoto.noFolder");
    }
    return action === "upload" ? message("next.personPhoto.saveFailed") : message("next.personPhoto.removeFailed");
  }

  async function uploadPhotoDirectly(personId: string, file: File) {
    photoBusyByPerson.set(personId, "upload");
    photoError = "";
    try {
      await uploadPersonPhoto(personId, file, AbortSignal.timeout(30_000));
      refreshLibrary?.();
    } catch (error) {
      if (error instanceof LibraryError && error.code === "photo_saved_not_selected") refreshLibrary?.();
      if (mounted && person.id === personId) photoError = photoErrorMessage(error, "upload");
    } finally {
      photoBusyByPerson.delete(personId);
    }
  }

  async function onPhotoChosen(event: Event & { currentTarget: HTMLInputElement }) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    const personId = person.id;
    const personName = person.name;
    if (!file || !photoEditable || photoBusyByPerson.has(personId)) return;
    photoError = "";
    if (file.size > MAX_PHOTO_BYTES) {
      photoError = message("next.personPhoto.tooLarge");
      return;
    }
    if (isLikelySvgFile(file) || file.size === 0) {
      await uploadPhotoDirectly(personId, file);
      return;
    }
    const opener = personMenuTrigger;
    const generation = ++photoRequestGeneration;
    photoBusyByPerson.set(personId, "load");
    let decoded: DecodedCropPhoto | null;
    try {
      decoded = await decodePhotoForCrop(file, file.name);
    } finally {
      photoBusyByPerson.delete(personId);
    }
    if (!mounted || generation !== photoRequestGeneration || !photoEditable || person.id !== personId) {
      decoded?.revoke();
      return;
    }
    if (decoded) {
      closeCropSession();
      cropSession = { id: ++nextCropSessionId, personId, personName, photo: decoded, opener };
      return;
    }
    // Fall back to direct upload when the browser cannot decode the image (e.g. HEIC on Linux/Chromium).
    await uploadPhotoDirectly(personId, file);
  }

  async function onAdjustPhoto() {
    const avatar = person.avatar;
    const personId = person.id;
    const personName = person.name;
    if (!avatar || !photoEditable || photoBusyByPerson.has(personId)) return;
    const opener = personMenuTrigger;
    const expectedAvatarKey = photoCacheKey(personId, avatar);
    const generation = ++photoRequestGeneration;
    activeLoadController?.abort();
    const controller = new AbortController();
    activeLoadController = controller;
    const linked = createLinkedTimeoutSignal(controller.signal, 15_000);
    photoBusyByPerson.set(personId, "load");
    photoError = "";
    try {
      const blob = await fetchPersonPhotoBlob(personId, avatar, false, linked.signal);
      if (
        !mounted ||
        generation !== photoRequestGeneration ||
        !photoEditable ||
        person.id !== personId ||
        currentAvatarKey !== expectedAvatarKey
      ) {
        return;
      }
      const decoded = await decodePhotoForCrop(blob, avatar.path || "person_photo.png");
      if (
        !mounted ||
        generation !== photoRequestGeneration ||
        !photoEditable ||
        person.id !== personId ||
        currentAvatarKey !== expectedAvatarKey
      ) {
        decoded?.revoke();
        return;
      }
      if (!decoded) {
        photoError = message("next.personPhoto.loadFailed");
        return;
      }
      closeCropSession();
      cropSession = {
        id: ++nextCropSessionId,
        personId,
        personName,
        photo: decoded,
        avatarKey: expectedAvatarKey,
        opener,
      };
    } catch {
      if (mounted && generation === photoRequestGeneration && person.id === personId && !controller.signal.aborted) {
        photoError = message("next.personPhoto.loadFailed");
      }
    } finally {
      linked.cleanup();
      if (activeLoadController === controller) activeLoadController = null;
      photoBusyByPerson.delete(personId);
    }
  }

  async function onSaveCroppedPhoto(session: PhotoCropSession, file: File, signal: AbortSignal) {
    if (
      !mounted ||
      !photoEditable ||
      person.id !== session.personId ||
      cropSession?.id !== session.id ||
      (session.avatarKey !== undefined && currentAvatarKey !== session.avatarKey)
    ) {
      closeCropSession(session);
      throw new LibraryError(409, "stale_photo");
    }
    const personId = session.personId;
    const linked = createLinkedTimeoutSignal(signal, 30_000);
    photoBusyByPerson.set(personId, "upload");
    photoError = "";
    try {
      await uploadPersonPhoto(personId, file, linked.signal);
      closeCropSession(session);
      refreshLibrary?.();
    } catch (error) {
      if (!(error instanceof LibraryError) || error.code !== "photo_saved_not_selected") throw error;
      closeCropSession(session);
      refreshLibrary?.();
      if (mounted && person.id === personId) photoError = photoErrorMessage(error, "upload");
    } finally {
      linked.cleanup();
      photoBusyByPerson.delete(personId);
    }
  }

  async function onRemovePhoto() {
    const personId = person.id;
    if (photoBusyByPerson.has(personId)) return;
    photoBusyByPerson.set(personId, "remove");
    photoError = "";
    try {
      await removePersonPhoto(personId, AbortSignal.timeout(15_000));
      refreshLibrary?.();
    } catch (error) {
      if (mounted && person.id === personId) photoError = photoErrorMessage(error, "remove");
    } finally {
      photoBusyByPerson.delete(personId);
    }
  }
</script>

<header class="person-heading">
  <div class="person-photo">
    <Avatar
      {person}
      size={256}
      class="person-avatar"
      onDecodeError={(failed: boolean) => {
        photoDecodeFailed = failed;
      }}
      onImageReady={(ready: boolean) => {
        photoDisplayed = ready;
      }}
    />
    {#if photoBusy}
      <span class="person-photo-busy" aria-hidden="true"><Hourglass size={16} /></span>
    {/if}
  </div>
  <div class="person-summary">
    <h1>{person.name}</h1>
    <PersonSex
      fact={sex.fact}
      busy={sex.busy}
      {busyStatus}
      statusMessage={sex.statusMessage}
      errorMessage={sex.errorMessage}
    />
  </div>
  {#if edit}
    <input bind:this={photoInput} hidden type="file" accept={PHOTO_ACCEPT} onchange={onPhotoChosen} />
  {/if}
  {#if edit || sex.canDetect}
    {#key person.id}
      <ActionMenu
        bind:trigger={personMenuTrigger}
        icon={Ellipsis}
        label={message("next.shell.personSettings")}
        disabled={!edit && sex.busy}
      >
        {#snippet children(close: () => void)}
          {#if edit}
            <button
              type="button"
              role="menuitem"
              onclick={() => {
                close();
                edit?.();
              }}
            >
              {text.editPerson}
            </button>
            <hr class="file-overflow-sep" />
            <button
              type="button"
              role="menuitem"
              disabled={photoBusy !== null}
              onclick={() => {
                close();
                photoInput?.click();
              }}
            >
              {photoBusy === "upload" ? photoStatus : message("next.personPhoto.choose")}
            </button>
            {#if canAdjustPhoto}
              <button
                type="button"
                role="menuitem"
                disabled={photoBusy !== null}
                onclick={() => {
                  close();
                  void onAdjustPhoto();
                }}
              >
                {photoBusy === "load" ? photoStatus : message("next.personPhoto.adjust")}
              </button>
            {/if}
            {#if person.avatar?.removable}
              <button
                type="button"
                role="menuitem"
                class="file-overflow-danger"
                disabled={photoBusy !== null}
                onclick={() => {
                  close();
                  void onRemovePhoto();
                }}
              >
                {photoBusy === "remove" ? photoStatus : message("next.personPhoto.remove")}
              </button>
            {/if}
          {/if}
          {#if sex.canDetect || (edit && sex.correctionHref)}
            {#if edit}<hr class="file-overflow-sep" />{/if}
            {#if sex.canDetect}
              <button
                type="button"
                role="menuitem"
                disabled={sex.busy}
                onclick={() => {
                  close();
                  void sex.detect();
                }}
              >
                {sex.detectLabel}
              </button>
            {/if}
            {#if edit && sex.correctionHref}
              <a role="menuitem" href={sex.correctionHref} onclick={close}>
                {message("next.ui.routes.personSex.correct-sample-sex")}
              </a>
            {/if}
          {/if}
          {#if edit}
            <hr class="file-overflow-sep" />
            <button
              type="button"
              role="menuitem"
              class="file-overflow-danger"
              onclick={() => {
                close();
                libraryEdit?.open({ kind: "remove_person", person });
              }}
            >
              {text.removePersonFlow}
            </button>
          {/if}
        {/snippet}
      </ActionMenu>
    {/key}
  {/if}
  {#if person.catalog_unreadable}<p class="person-warning" role="status">{metaText.catalogUnreadable}</p>{/if}
  {#if person.note}<p>{person.note}</p>{/if}
  {#if heicUndisplayable}
    <p class="person-photo-note" role="status">{message("next.personPhoto.heicUnsupported")}</p>
  {/if}
  {#if photoError}
    <p class="person-photo-error" role="alert">{photoError}</p>
  {/if}
</header>

{#if realign}
  <aside class="notice person-realign" aria-label={text.realignJob}>
    <div>
      <strong>
        {realign.status === "running" && !realign.cancel_requested
          ? message("next.intake.realignRunning")
          : realign.cancel_requested
            ? message("next.intake.realignStopping")
            : message("next.intake.realignQueued")}
      </strong>
      <p>
        {#if realignSource}{message("next.intake.realignOriginal", { file: realignSource.name })}{/if}
        {#if !realign.cancel_requested}{message("next.ui.routes.personPage.the-new-alignment-will-be-available")}{/if}
      </p>
    </div>
    <JobProgress job={realign} />
  </aside>
{:else if work && !active(work)}
  {#key work.id}<PersonJobFailure job={work} {api} {store} {person} />{/key}
{/if}
{#if fixes.length}
  <aside class="notice library-notice person-notice">
    <Wrench size={18} aria-hidden="true" />
    <div>
      <strong>{text.reviewCount(fixes.length)}</strong>
      <span>
        {fixes.length === 1 && fixes[0] ? `${fixes[0].name} · ${fileIssue(fixes[0])}` : text.reviewFixHelp}
        {#if kinds.has("RAW") && sources.some((file) => file.tag === "RAW")}
          {message("next.ui.routes.personPage.the-dna-test-kit-can-still")}{/if}
      </span>
    </div>
    <div class="library-notice-actions">
      {#if quickFix && !quickFix.busy && quickFix.count(person.id)}
        <button
          class="ui-button"
          type="button"
          data-kind="primary"
          data-size="small"
          onclick={(event) => quickFix?.open(event.currentTarget, person.id)}
        >
          {text.quickFix(quickFix.count(person.id))}
        </button>
      {/if}
      <button class="ui-button" type="button" data-size="small" onclick={() => review(fixes)}>{text.reviewFix}</button>
    </div>
  </aside>
{/if}

<div class="person-body" class:with-tasks={!remote() && files.length > 0 && !readsOnly}>
  <div class="person-content">
    {#if installed && savedSources.length}
      <PersonAncestry
        {person}
        {sources}
        preferred={alignment}
        results={saved}
        loading={lookups.some(({ lookup }) => lookup.state === "checking")}
        unavailable={lookups.some(({ lookup }) => lookup.state === "unavailable")}
        retry={() => history.retry()}
        {calc}
        {api}
        {onSubmitted}
      />
    {/if}
    {#if coverageFile}
      <PersonCoverage
        showSex={false}
        {person}
        files={coverageFiles}
        file={coverageFile}
        results={coverageResults}
        select={selectCoverage}
        {installed}
        linkFile
        {calc}
        {api}
        {onSubmitted}
        bind:heading={coverageHeading}
      />
    {/if}
    <section class="person-section">
      <div class="person-section-head">
        <h2>{text.filesHeading}</h2>
        {#if generatedCount > 0}
          <label class="hide-generated-toggle">
            <input type="checkbox" bind:checked={hideGenerated} bind:this={hideGeneratedInput} />
            <span>{message("next.files.hideGenerated", { count: String(generatedCount) })}</span>
          </label>
        {/if}
        {#if edit && files.length}<a class="ui-button" data-kind="primary" data-size="small" href={addHref(person)}>
            <Plus size={16} aria-hidden="true" />{text.addFor(person.name)}
          </a>{/if}
      </div>
      {#if originError}<p class="library-edit-error" role="alert">{originError}</p>{/if}
      {#if visibleFiles.length}
        <StorageBreakdown files={visibleFiles} />
        <PersonSources
          {person}
          files={visibleFiles}
          {review}
          {unlist}
          toggleOrigin={libraryEdit?.version ? handleToggleOrigin : undefined}
          {moveFile}
          {openViewer}
          {jobs}
          {work}
          suppressProgressJobId={realign?.id}
          {showCoverage}
          microarrayStats={microarrayRowAction}
          manage={libraryManage}
          {api}
          onRepairSubmitted={onSubmitted}
          {refreshLibrary}
          preferred={alignment}
        />
      {:else if files.length}
        <div class="person-empty">
          <p>{message("next.files.allGeneratedHidden")}</p>
          <button
            type="button"
            class="ui-button"
            onclick={() => {
              hideGenerated = false;
              hideGeneratedInput?.focus();
            }}
          >
            {message("next.files.showGenerated")}
          </button>
        </div>
      {:else}
        <div class="person-empty">
          <p>{text.personNoFiles}</p>
          {#if edit}<a class="ui-button" href={addHref(person)}>
              <Plus size={16} aria-hidden="true" />{text.add}
            </a>{/if}
        </div>
      {/if}
      {#if realign || alignment || realignHelp}
        <details class="realign-lesson">
          <summary>
            {realignHelp
              ? message("next.intake.whyGRCh38")
              : message("next.ui.routes.personPage.why-make-a-new-alignment")}
          </summary>
          <p>
            {message("next.ui.routes.personPage.different-builds-use-different-genome-coordinates")}
            {realignHelp ? message("next.intake.realignChoice") : message("next.intake.keepOriginal")}
            <a href={learnHref("reference", "liftover")}>
              {message("next.ui.routes.personPage.learn-about-reference-builds")}
            </a>
          </p>
          {#if !realign && (alignment?.job || realignHelp)}
            <div class="realign-links">
              {#if alignment?.job}
                <a class="ui-button" data-size="small" href={jobHref(alignment.job)}>{text.viewResult}</a>
              {:else}
                <a class="ui-button" data-size="small" href={toolFileHref("realign", person, olderAlignments)}>
                  {message("next.intake.planRealign")}
                </a>
              {/if}
            </div>
          {/if}
        </details>
      {/if}
    </section>
    {#if outputs.length || saved.length || (files.length && !readsOnly)}
      <PersonResults {person} {outputs} {jobs} {saved} {api} {openViewer} />
    {/if}
  </div>
  {#if !remote()}
    {#if files.length}
      <PersonTasks {person} {inventory} {sources} {jobs} transition={realign} preferred={alignment} />
    {:else}
      <section class="person-section">
        <div class="person-section-head">
          <h2>{message("next.ui.routes.personPage.what-you-can-do")}</h2>
          <a class="ui-button" data-size="small" href="/next/tasks">{text.allTools}</a>
        </div>
      </section>
    {/if}
  {/if}
</div>

{#if cropSession && cropSession.personId === person.id && photoEditable}
  {@const activeSession = cropSession}
  {#key activeSession.id}
    <PersonPhotoCropDialog
      photo={activeSession.photo}
      personName={activeSession.personName}
      returnFocusTo={activeSession.opener}
      onSave={(file: File, signal: AbortSignal) => onSaveCroppedPhoto(activeSession, file, signal)}
      onCancel={() => closeCropSession(activeSession)}
      formatError={(error) => photoErrorMessage(error, "upload")}
    />
  {/key}
{/if}

<style>
  .person-heading {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: start;
    column-gap: var(--sp-4);
  }
  .person-heading :global(.person-avatar) {
    inline-size: 64px;
    block-size: 64px;
  }
  .person-photo {
    display: flex;
    position: relative;
  }
  .person-photo-busy {
    position: absolute;
    inset-inline-end: 0;
    inset-block-end: 0;
    display: flex;
    padding: var(--sp-1);
    border-radius: 50%;
    background: var(--c-surface);
    color: var(--c-text);
  }
  .person-summary {
    min-inline-size: 0;
    overflow-wrap: break-word;
  }
  .person-summary h1 {
    margin: 0;
    line-height: 1.2;
    overflow-wrap: anywhere;
  }
  .person-photo-note {
    color: var(--c-text-2);
    font-size: var(--fs-sm, 13px);
  }
  .person-photo-error {
    color: var(--c-danger);
    font-size: var(--fs-sm, 13px);
  }
  .person-heading > p {
    grid-column: 2 / -1;
    overflow-wrap: anywhere;
    margin: 4px 0 0;
  }
  .person-warning {
    color: var(--c-warn);
  }
  .person-body {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0 28px;
  }
  @container main (min-width: 950px) {
    .person-body.with-tasks:has(> :global(.person-task-panel)) {
      grid-template-columns: minmax(0, 1fr) var(--person-task-width, 300px);
    }
  }
  @container main (min-width: 1200px) {
    .person-body {
      --person-task-width: 352px;
    }
  }
  .person-empty {
    display: grid;
    justify-items: start;
    gap: var(--sp-2);
  }
  .person-empty p {
    margin: 0;
  }
  .person-notice,
  .person-realign {
    margin-block: var(--section-gap) 0;
  }
  .person-realign {
    color: var(--c-text);
    background: color-mix(in srgb, var(--c-info-soft) 50%, var(--c-surface));
    border-color: color-mix(in srgb, var(--c-info) 38%, var(--c-border));
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
  }
  .person-realign p {
    margin: 2px 0 0;
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .realign-lesson {
    border-top: 1px solid var(--c-border);
    margin-block: 10px 0;
    padding-block-start: 7px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  .realign-lesson summary {
    cursor: pointer;
  }
  .realign-links {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 14px;
  }
  .hide-generated-toggle {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-size: var(--fs-sm, 13px);
    color: var(--c-text-2);
    margin-inline-start: auto;
    cursor: pointer;
  }
</style>
