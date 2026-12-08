<script lang="ts">
  import { formText } from "./form-text.ts";
  import { message as uiText } from "../locale.ts";
  import { onMount, tick, untrack } from "svelte";
  import { ChevronRight } from "@lucide/svelte";
  import ToolInstructions from "./ToolInstructions.svelte";
  import ToolActionSummary from "./ToolActionSummary.svelte";
  import FieldControl from "./FieldControl.svelte";
  import Preflight from "./Preflight.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import {
    ApiError,
    describe,
    estimate,
    lookupJob,
    newJobId,
    toolStarter,
    system,
    type Capabilities,
    type Description,
  } from "./api.ts";
  import { yDnaEligibility } from "../sample-sex.ts";
  import { libraryChoices, offlineRefHref, primaryInputs, repairDraft, sourcePath } from "./context.ts";
  import { estimateSummary } from "./estimates.ts";
  import type { Library } from "../library.ts";
  import { fieldType, type Draft, type Params } from "./schema.ts";
  import { initialRecipeDrafts, recipeFor, resolveRows, type PresentedField, type RegionMode } from "./recipes.ts";
  import { referenceText } from "../references/strings.ts";
  import TrioSources from "./TrioSources.svelte";
  import RecipeRegion from "./RecipeRegion.svelte";
  import ReferenceReadiness from "./ReferenceReadiness.svelte";
  import MultiSources from "./MultiSources.svelte";
  import LibraryPedigree from "./LibraryPedigree.svelte";
  import { linkedSources, sourceRule, syncSourcesUrl, type PickedSource } from "./multi-sources.ts";
  import { libraryPedigree } from "./pedigree.ts";
  import ToolRunStrip from "./ToolRunStrip.svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { onDependencyRecheck } from "../settings/dependency-route.ts";
  import CompatibilityStrip from "./CompatibilityStrip.svelte";
  import ModeChooser from "./ModeChooser.svelte";
  import { activeMode, inactiveFields, readinessConfig, recipeDefaults, recipeMode } from "./recipe-modes.ts";
  import { provideMicroarrayResources } from "../guided/microarray-resources.svelte.ts";
  import AlignMate from "./AlignMate.svelte";
  import ToolPreflightNotices from "./ToolPreflightNotices.svelte";
  import { onlineOnlyInputs, preflightFailure } from "./offline-preflight.ts";
  import DestructiveConfirmDialog from "./DestructiveConfirmDialog.svelte";
  import { needsDestructiveConfirmation } from "./destructive-confirm.ts";
  import {
    activeToolDrafts,
    applyToolDraftUpdate,
    prepareToolCheck,
    savedToolProblems,
    selectedToolSources,
    toolLibraryChoices,
    toolOutputPreview,
    toolRegionState,
    type ToolValidation,
    type ToolValidationContext,
  } from "./form-validation.ts";
  import * as toolSubmission from "./form-submission.ts";

  let {
    op,
    slug,
    library,
    jobsApi,
    person,
    file,
    linkedFiles,
    repair,
    onSubmitted,
  }: {
    op: string;
    slug: string;
    library?: Library;
    person: string | null;
    file: string | null;
    repair: string | null;
    jobsApi: JobsApi;
    linkedFiles?: string[];
    onSubmitted?: (id: string) => void;
  } = $props();
  let operation = $state<Description>();
  let hardware = $state<Capabilities>();
  let submission = $state(toolSubmission.initialToolSubmissionState());
  let drafts = $state<Record<string, Draft>>({});
  let errors = $state<Record<string, string>>({});
  let message = $state("");
  let inputNotice = $state("");
  let loadError = $state("");
  let phase = $state<"idle" | "starting" | "recovering">("idle");
  let checking = $state(false);
  let attempted = $state(false);
  let checkTimer: ReturnType<typeof setTimeout>;
  let checkToken = 0;
  let checkRequest: AbortController | undefined;
  let lastChecked: ToolValidation | undefined;
  let confirmPending = $state<{ params: Params; removalTargets?: readonly string[] }>();
  let selectedRegion = $state<RegionMode>();
  let chromosomeDraft = $state("");
  let sourceEditing = $state<boolean>();
  let sourceToggle = $state<HTMLButtonElement>();
  let initialized = false;
  let multiInitialized = false;
  let multiSelected = $state<PickedSource[]>([]);
  let linkedMissing = $state(false);
  let useLibraryPed = $state(false);
  let preflightPanel = $state<HTMLElement>();
  let preflightError = $state<ApiError>();
  let selectedMode = $state("");
  let paired = $state(false);
  let onlineNotices = $state<{
    confirmOrRun: (action: () => void) => void;
    confirmAgain: (action: () => void) => void;
  }>();
  let confirmedOnlineKey = $state("");
  const controller = new AbortController();
  const microarray = provideMicroarrayResources({
    enabled: untrack(() => op === "microarray"),
    onResourceUpdate: handleResourceUpdate,
  });
  const recipe = $derived(recipeFor(op, slug));
  const mode = $derived(operation && recipeMode(op, operation.params));
  const modeValue = $derived(selectedMode || (mode && activeMode(mode.options, drafts)));
  const multi = $derived(operation && sourceRule(op, operation.params));
  const familyOption = $derived(op === "ancestry/relate" && operation?.params.properties.pedigree_records);
  const requirePair = $derived(op === "ancestry/relate" && operation?.params.properties.require_pair);
  const family = $derived(libraryPedigree(library?.people ?? [], multiSelected));
  const inactive = $derived(inactiveFields(op, drafts));
  const hiddenFields = $derived(
    new Set([
      ...(multi ? [multi.field, ...(multi.primary ? [multi.primary, "input"] : [])] : []),
      ...(familyOption ? ["pedigree_records", ...(useLibraryPed ? ["ped"] : [])] : []),
      ...(requirePair ? ["require_pair"] : []),
      ...inactive,
    ])
  );
  const dryRunAvailable = $derived(
    recipe?.dryRun &&
      operation?.params.properties.dry_run &&
      fieldType(operation.params.properties.dry_run) === "boolean"
  );
  const rows = $derived(
    operation
      ? resolveRows(operation.params, recipe, op).filter(
          ({ name }) => !hiddenFields.has(name) && (name !== "dry_run" || !dryRunAvailable)
        )
      : []
  );
  const { pending, pendingParams, canReplay, checked, job, dryRunJob } = $derived(submission);
  const busy = $derived(phase !== "idle" || Boolean(pending));
  const inputsLocked = $derived(busy || Boolean(job));
  const primary = $derived(
    operation
      ? primaryInputs(op, operation.params).filter(
          ({ name }) => !hiddenFields.has(name) && (op !== "vcf/trio" || name === "proband")
        )
      : []
  );
  const trio = $derived(rows.filter(({ name }) => recipe?.sourceRoles && Object.hasOwn(recipe.sourceRoles, name)));
  const isSource = (name: string) => primary.some((f) => f.name === name) || (op === "reads/align" && name === "r2");
  const sourceRows = $derived(op === "vcf/trio" ? [] : rows.filter(({ name }) => isSource(name)));
  const sourceFields = $derived(new Set([...sourceRows, ...trio].map(({ name }) => name)));
  const mate = $derived(op === "reads/align" ? sourceRows.find(({ name }) => name === "r2") : undefined);
  const choices = $derived(toolLibraryChoices(library, person, primary, op));
  const sources = $derived(selectedToolSources(choices, drafts));
  const [source] = $derived(sources);
  const multipleSources = $derived(sources.filter((entry) => entry.array));
  const selectedPerson = $derived(library?.people.find(({ id }) => id === person));
  const launch = $derived(toolStarter(op, person, file, library?.people, multiSelected));
  const action = $derived(recipe?.action ?? "Start");
  const region = $derived(toolRegionState(rows, recipe, drafts, selectedRegion, chromosomeDraft));
  const { regionChooser, regionGene, panelScope, allowWhole, regionMode, regionValue } = $derived(region);
  const sharedTrio = $derived(
    trio.length &&
      typeof drafts.proband === "string" &&
      drafts.proband &&
      (drafts.proband === drafts.mother ||
        drafts.proband === drafts.father ||
        (drafts.mother && drafts.mother === drafts.father))
  );
  const essentials = $derived(
    rows.filter(
      (field) =>
        !field.advanced &&
        (!mode?.options.some(({ value }) => field.name === value) || field.name === modeValue) &&
        !sourceFields.has(field.name) &&
        (!regionGene || field.name !== "gene") &&
        field.name !== panelScope?.name
    )
  );
  const advanced = $derived(rows.filter((field) => field.advanced && !sourceFields.has(field.name)));
  const hasSourceError = $derived(sourceRows.some((field) => field !== mate && errors[field.name]));
  const showSource = $derived(hasSourceError || (sourceEditing ?? !source));
  const outdir = $derived(drafts.outdir || drafts.output);
  const output = $derived(toolOutputPreview(op, recipe, drafts));
  const readiness = $derived(readinessConfig(op, slug, source?.file.build, drafts));
  const offlineData = $derived(
    op.startsWith("vep/") ||
      op.startsWith("vcf/") ||
      ["reads/align", "reads/realign", "health/callability"].includes(op)
  );
  const extraMate = $derived(paired && typeof drafts.r2 === "string" ? drafts.r2.split(/[/\\]/).at(-1) : "");
  const checkContext = $derived(operation && toolCheckContext(operation));
  const validation = $derived(checkContext && prepareToolCheck(checkContext));
  const plan = $derived(toolSubmission.activeToolPlan(submission));
  const onlineOnlyFiles = $derived(
    onlineOnlyInputs({
      schema: operation?.params,
      values: checkContext ? activeToolDrafts(checkContext) : {},
      library,
      multi: multiSelected,
      diagnostics: plan?.diagnostics,
    })
  );
  const onlineOnlyKey = $derived(onlineOnlyFiles.map(({ id }) => id).join(","));
  const onlineOnlyNeedsConfirm = $derived(Boolean(onlineOnlyKey) && confirmedOnlineKey !== onlineOnlyKey);
  const allowOnline = $derived(toolSubmission.onlineOnlyApproval(submission, onlineOnlyKey, confirmedOnlineKey));
  const ySource = $derived(
    libraryChoices(library, null).find(({ file }) => sourcePath(file) === validation?.params.input)
  );
  const eligibility = $derived(yDnaEligibility(op, ySource?.file, drafts.force === true));
  const blocked = $derived(eligibility.blocked);
  const blockingDiagnostic = $derived(plan?.diagnostics.find(({ severity }) => severity === "error"));
  const pendingProblems = $derived(
    pending
      ? savedToolProblems(op, validation, pendingParams, microarray.aadr2mInstalled, microarray.refreshFailed)
      : {}
  );
  const incomplete = $derived(Object.values(pending ? pendingProblems : (validation?.problems ?? {}))[0]);
  const replayBlocked = $derived(toolSubmission.isReplayBlocked(submission, { blocked, incomplete, preflightError }));
  const estimates = $derived(plan && estimateSummary(plan));
  async function load() {
    loadError = "";
    try {
      operation = await describe(op, controller.signal);
      Object.assign(
        drafts,
        recipeDefaults(op, operation.params),
        initialRecipeDrafts(op, slug),
        repairDraft(op, repair, operation.params)
      );
    } catch (error) {
      if (!controller.signal.aborted)
        loadError = error instanceof ApiError ? error.message : formText.couldNotLoadThisTool;
    }
  }
  onMount(() => {
    onDependencyRecheck(controller.signal, () => {
      if (toolSubmission.canReplayPending(submission) && phase === "idle" && !checking)
        void validatePendingReadiness(false);
      else if (validation && !job && !busy && !blocked) void checkInputs(validation, false);
    });
    void load();
    void system(controller.signal)
      .then((value) => {
        hardware = value;
      })
      .catch(() => {});
    return () => {
      controller.abort();
      cancelCheck();
    };
  });
  $effect(() => {
    if (initialized || !library || !operation || !primary.length) return;
    initialized = true;
    const entry = file
      ? choices.find(({ file: candidate }) => candidate.id === file)
      : person && choices.length === 1
        ? choices[0]
        : undefined;
    if (entry && !primary.some(({ name }) => Object.hasOwn(drafts, name))) update(entry.field, entry.path);
  });

  $effect(() => {
    if (multiInitialized || !library || !multi) return;
    multiInitialized = true;
    multiSelected = linkedSources(multi, library, linkedFiles, person, file);
    linkedMissing =
      linkedFiles !== undefined
        ? multiSelected.length < linkedFiles.length
        : Boolean(file && !multiSelected.some((entry) => entry.file?.id === file) && multi.minimum > 0);
    invalidateCheck();
  });

  function chooseMulti(next: PickedSource[]) {
    multiInitialized = true;
    multiSelected = next;
    if (!next.some(({ person }) => person)) useLibraryPed = false;
    linkedMissing = false;
    syncSourcesUrl(next);
    if (multi) delete errors[multi.field];
    invalidateCheck();
  }

  function choosePedigree(useLibrary: boolean) {
    useLibraryPed = useLibrary;
    delete errors.ped;
    invalidateCheck();
  }

  function chooseLibrary(id: string) {
    const picked = choices.find(({ file }) => file.id === id);
    const previous = source;
    if (picked?.array) {
      const current = drafts[picked.field];
      const paths = typeof current === "string" ? current.split(/\r?\n/).filter((line) => line.trim()) : [];
      if (!paths.includes(picked.path)) update(picked.field, [...paths, picked.path].join("\n"));
    } else if (picked) {
      update(picked.field, picked.path);
    }
    if (previous && !previous.array && previous.field !== picked?.field && drafts[previous.field] === previous.path)
      update(previous.field, "");
    if (picked && sourceEditing === undefined) void tick().then(() => sourceToggle?.focus());
  }

  function update(name: string, value: Draft) {
    const notice = applyToolDraftUpdate({
      op,
      name,
      value,
      drafts,
      errors,
      sourceRoles: recipe?.sourceRoles,
      operation,
      modeOptions: mode?.options,
      rows,
    });
    if (notice !== undefined) inputNotice = notice;
    invalidateCheck();
  }

  function invalidateCheck() {
    cancelCheck();
    lastChecked = undefined;
    submission = toolSubmission.invalidateToolCheck(submission);
    confirmPending = undefined;
    message = "";
    preflightError = undefined;
  }

  function handleResourceUpdate() {
    if (job || busy || !validation || blocked) {
      if (!job && !busy) cancelCheck();
      lastChecked = undefined;
      submission = toolSubmission.clearCheckedState(submission);
      if (toolSubmission.canReplayPending(submission) && phase === "idle") void validatePendingReadiness(false, false);
      return;
    }
    if (
      !incomplete ||
      checked ||
      plan ||
      checking ||
      attempted ||
      Object.keys(errors).length ||
      validation.problems.formats
    ) {
      void checkInputs(validation, false);
    }
  }

  function cancelCheck() {
    clearTimeout(checkTimer);
    checkToken++;
    checkRequest?.abort();
    checking = false;
  }

  function chooseRegion(mode: RegionMode) {
    if (mode === regionMode) return;
    selectedRegion = mode;
    delete errors.region;
    if (regionGene) delete errors.gene;
    if (panelScope) delete errors.bed;
    invalidateCheck();
  }

  function chooseMode(value: string) {
    selectedMode = value;
    invalidateCheck();
  }

  function editRegion(value: string) {
    if (regionMode === "chromosomes") {
      chromosomeDraft = value;
      delete errors.region;
      invalidateCheck();
    } else if (regionMode === "coordinates" || regionMode === "gene") {
      update(regionMode === "gene" ? "gene" : "region", value);
    }
  }

  function toolCheckContext(details: Description): ToolValidationContext {
    return {
      op,
      slug,
      details,
      drafts,
      inactive,
      hasMate: Boolean(mate),
      paired,
      modeOptions: mode?.options,
      modeValue,
      multi,
      multiSelected,
      familyOption: Boolean(familyOption),
      useLibraryPed,
      familyRecords: family.map(({ record }) => record),
      regionChooser,
      regionGene,
      hasPanelScope: Boolean(panelScope),
      regionMode,
      regionValue,
      requirePair: Boolean(requirePair),
      aadr2mInstalled: microarray.aadr2mInstalled,
      aadrCheckFailed: microarray.refreshFailed,
      trioCount: trio.length,
      repair,
      sourcePerson: source?.person,
    };
  }

  $effect(() => {
    const candidate = validation;
    if (!candidate) return;
    if (Object.keys(candidate.problems).length) {
      untrack(() => {
        if (checked || plan || checking) {
          if (job || busy) {
            cancelCheck();
            lastChecked = undefined;
            submission = toolSubmission.clearCheckedState(submission);
          } else {
            void checkInputs(candidate, false);
          }
        }
      });
      return;
    }
    if (!candidate.entered || blocked || onlineOnlyNeedsConfirm || candidate === lastChecked) return;
    checkTimer = setTimeout(() => {
      if (!busy && !job && !controller.signal.aborted) void checkInputs(candidate, false);
    }, 400);
    return () => clearTimeout(checkTimer);
  });

  function preflight(event: SubmitEvent) {
    event.preventDefault();
    if (!validation || busy || blocked) return;
    if (Object.keys(validation.problems).length) {
      void checkInputs(validation, true);
      return;
    }
    onlineNotices?.confirmOrRun(() => void tick().then(() => validation && void checkInputs(validation, true)));
  }

  async function checkRequestState(
    target: toolSubmission.CheckTarget,
    params: Params,
    problems: Record<string, string>,
    manual: boolean
  ): Promise<boolean> {
    cancelCheck();
    if (target === "replay") lastChecked = undefined;
    errors = problems;
    submission = toolSubmission.beginCheck(submission, target);
    message = target === "replay" ? formText.theServerHasNotRecordedThis : "";
    preflightError = undefined;
    if (Object.keys(problems).length) {
      message = formText.checkTheHighlightedFieldsBeforeContinuing;
      if (manual) {
        await tick();
        document.getElementById(`tool-field-${Object.keys(problems)[0]}`)?.focus();
      }
      return false;
    }
    const token = checkToken;
    const request = (checkRequest = new AbortController());
    checking = true;
    attempted = true;
    try {
      const result = await estimate(op, params, request.signal);
      if (token !== checkToken) return false;
      submission = toolSubmission.recordCheckResult(submission, target, params, result);
      return result.ready;
    } catch (error) {
      if (token !== checkToken) return false;
      const failure = preflightFailure(error);
      preflightError = failure.diagnostic;
      message = failure.message;
      return false;
    } finally {
      if (token === checkToken) {
        checking = false;
        const checkedPlan = target === "replay" ? submission.replayPlan : submission.plan;
        if (manual && (target !== "replay" || !checkedPlan?.ready)) {
          await tick();
          if (token === checkToken) preflightPanel?.focus();
        }
      }
    }
  }

  function checkInputs(candidate: ToolValidation, manual: boolean) {
    lastChecked = candidate;
    return checkRequestState("normal", candidate.params, candidate.problems, manual);
  }

  async function validatePendingReadiness(manual: boolean, refreshResources = true): Promise<boolean> {
    if (!toolSubmission.canReplayPending(submission) || blocked) return false;
    cancelCheck();
    const refreshed = refreshResources && op === "microarray" ? await microarray.refresh() : true;
    if (controller.signal.aborted || !toolSubmission.canReplayPending(submission)) return false;
    const params = submission.pendingParams;
    const checkFailed = microarray.refreshFailed || (refreshResources && op === "microarray" && !refreshed);
    const problems = savedToolProblems(op, validation, params, microarray.aadr2mInstalled, checkFailed);
    const ready = await checkRequestState("replay", params, problems, manual);
    return ready && !controller.signal.aborted && toolSubmission.canReplayPending(submission);
  }

  async function recover() {
    if (!pending) return;
    cancelCheck();
    phase = "recovering";
    submission = { ...submission, canReplay: false };
    try {
      submitted((await lookupJob(pending)).id, pendingParams?.dry_run === true);
    } catch (error) {
      const unknownJob = error instanceof ApiError && error.code === "unknown_job";
      submission = toolSubmission.markLookupFailed(submission, unknownJob);
      if (unknownJob) await validatePendingReadiness(false);
      else message = formText.couldNotConfirmTheJobCheck;
    } finally {
      phase = "idle";
    }
  }

  async function retryAfterOnlineOnlyChange(recheck: () => Promise<boolean>, retry: () => Promise<void>) {
    // The online-only files changed after they were approved: check again and show the new list.
    phase = "idle";
    if (await recheck()) {
      await tick();
      onlineNotices?.confirmAgain(() => void retry());
    }
  }

  async function replay() {
    if (!toolSubmission.canReplayPending(submission) || phase !== "idle" || checking || blocked) return;
    if (!(await validatePendingReadiness(true))) return;
    if (onlineOnlyNeedsConfirm) {
      onlineNotices?.confirmOrRun(() => void replay());
      return;
    }
    if (!toolSubmission.canReplayPending(submission)) return;
    const { pending: pendingId, pendingParams: savedParams } = submission;
    phase = "starting";
    submission = { ...submission, canReplay: false };
    try {
      submitted((await launch(savedParams, pendingId, allowOnline)).id, savedParams.dry_run === true);
    } catch (error) {
      if (error instanceof ApiError && error.code === "file_online_only") {
        submission = toolSubmission.markLookupFailed(submission, true);
        await retryAfterOnlineOnlyChange(() => validatePendingReadiness(true), replay);
      } else {
        await recover();
      }
    } finally {
      phase = "idle";
    }
  }

  async function run(dryRun = false, confirmed = false) {
    if (!checked || busy || checking || blocked || job || incomplete) return;
    if (onlineOnlyNeedsConfirm) {
      onlineNotices?.confirmOrRun(() => void run(dryRun, confirmed));
      return;
    }
    if (!confirmed && needsDestructiveConfirmation(operation, dryRun)) {
      confirmPending = { params: { ...checked }, removalTargets: submission.plan?.removal_targets };
      return;
    }
    confirmPending = undefined;
    const id = newJobId();
    const params = toolSubmission.buildSubmissionParams(checked, dryRun);
    phase = "starting";
    message = "";
    try {
      submitted((await launch(params, id, allowOnline)).id, params.dry_run === true);
    } catch (error) {
      if (error instanceof ApiError && error.code === "file_online_only" && validation) {
        const candidate = validation;
        await retryAfterOnlineOnlyChange(
          () => checkInputs(candidate, true),
          () => run(dryRun, confirmed)
        );
      } else if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
        preflightError = error;
        submission = toolSubmission.markSubmissionRejected(submission, params.dry_run === true);
      } else {
        lastChecked = undefined;
        submission = toolSubmission.markSubmissionUncertain(submission, id, params);
        await recover();
      }
    } finally {
      phase = "idle";
    }
  }

  function submitted(id: string, dryRun: boolean) {
    const result = toolSubmission.completeSubmission(submission, id, dryRun);
    submission = result.state;
    if (!result.state.checked) lastChecked = undefined;
    message = "";
    preflightError = undefined;
    onSubmitted?.(id);
    const unconfirmedOnline = toolSubmission.hasUnconfirmedOnlineInput(onlineOnlyFiles, confirmedOnlineKey);
    if (result.needsFreshCheck && validation && !blocked && !unconfirmedOnline && !controller.signal.aborted) {
      void checkInputs(validation, false);
    }
  }

  function editInputs() {
    invalidateCheck();
    if (validation && !blocked) void checkInputs(validation, false);
  }

  function runAgain() {
    if (!checked || incomplete) return editInputs();
    submission = { ...submission, job: "" };
    void run();
  }
</script>

{#snippet control(field: PresentedField)}
  <FieldControl
    {field}
    {op}
    value={drafts[field.name]}
    error={errors[field.name]}
    disabled={inputsLocked}
    update={(value: Draft) => update(field.name, value)}
  />
{/snippet}

{#if loadError}
  <p role="alert">{loadError}</p>
  <button type="button" class="ui-button" onclick={load}>{formText.tryAgain}</button>
{:else if !operation}
  <p role="status">{formText.loadingToolOptions}</p>
{:else}
  <ToolInstructions {slug} {recipe} />
  {#if dryRunJob}{#key dryRunJob}<JobReceipt id={dryRunJob} {op} api={jobsApi} dryRun />{/key}{/if}
  <form onsubmit={preflight} novalidate>
    {#if sourceRows.length}
      <section class="source" aria-label={formText.source}>
        <div class="source-line">
          {#if source}
            <span>{formText.for} <strong>{source.name}</strong></span>
            <span class="tag">{source.file.tag}</span>
            <span class="source-file">{source.file.name}</span>
            {#if extraMate}<span class="source-file">{extraMate}</span>{/if}
            {#if sources.length > 1 && multipleSources.length < 2}<span>
                +{sources.length - 1}
                {formText.more}
              </span>{/if}
          {:else}
            <span>
              {selectedPerson
                ? uiText("next.ui.tools.toolForm.for-value1", { value1: selectedPerson.name })
                : formText.chooseTheSourceForThisRecipe}
            </span>
          {/if}
          <button
            bind:this={sourceToggle}
            type="button"
            class="ui-button"
            data-kind="quiet"
            data-size="small"
            disabled={inputsLocked || hasSourceError}
            aria-controls="tool-source-fields"
            aria-expanded={showSource}
            onclick={() => (sourceEditing = !showSource)}
          >
            {showSource ? formText.hideSourceOptions : formText.change}
          </button>
        </div>
        {#if multipleSources.length > 1}
          <ul class="sheet sheet-rows source-list" aria-label={formText.selectedLibraryFiles}>
            {#each multipleSources as entry (entry.file.id)}
              <li>
                <strong>{entry.name}</strong><span class="tag">{entry.file.tag}</span>
                <span class="source-file">{entry.file.name}</span>{#if entry.file.build}<span>
                    {entry.file.build}
                  </span>{/if}
              </li>
            {/each}
          </ul>
        {/if}
        <div class="sheet sheet-pad sheet-rows settings source-fields" id="tool-source-fields" hidden={!showSource}>
          {#if choices.length}
            <div class="library-choose">
              <label for="tool-library-source">{formText.libraryFile}</label>
              <select
                id="tool-library-source"
                class="tool-input"
                value={source?.file.id ?? ""}
                disabled={inputsLocked}
                onchange={(event) => chooseLibrary(event.currentTarget.value)}
              >
                <option value="">{formText.chooseAFileOrBrowseBelow}</option>
                {#each choices as item (item.file.id)}
                  <option value={item.file.id}>{item.name} · {item.file.name} ({item.file.tag})</option>
                {/each}
              </select>
            </div>
          {:else}<p class="source-note">{formText.noCompatibleLibraryFilesBrowseAn}</p>{/if}
          {#each sourceRows as field (field.name)}
            {#if field !== mate}{@render control(field)}{/if}
          {/each}
        </div>
        {#if file && !choices.some((item) => item.file.id === file) && !multiSelected.some((entry) => entry.file?.id === file)}
          <p class="source-note">{formText.theLinkedFileIsNotAvailable}</p>
        {/if}
        {#if mate}
          <AlignMate
            field={mate}
            {library}
            person={source?.person ?? person}
            primary={source?.file.id}
            {paired}
            value={drafts.r2}
            error={errors.r2}
            disabled={inputsLocked}
            update={(value: Draft) => update("r2", value)}
            change={(value: boolean) => {
              paired = value;
              delete errors.r2;
              invalidateCheck();
            }}
          />
        {/if}
      </section>
    {:else if trio.length && recipe?.sourceRoles}
      <TrioSources
        {library}
        fields={trio}
        roles={recipe.sourceRoles}
        {drafts}
        {errors}
        disabled={inputsLocked}
        {update}
      />
    {/if}
    {#if multi}
      <MultiSources
        rule={multi}
        {library}
        selected={multiSelected}
        error={errors[multi.field]}
        {linkedMissing}
        disabled={inputsLocked}
        change={chooseMulti}
      />
    {/if}
    {#if familyOption}
      <LibraryPedigree rows={family} enabled={useLibraryPed} disabled={inputsLocked} change={choosePedigree} />
    {/if}
    {#if inputNotice}<p class="notice" role="status">{inputNotice}</p>{/if}
    {#if op === "reads/align" && source && !source.person}
      <div class="notice tool-caveat unassigned">
        <div>
          <strong>{formText.theseReadsAreUnassigned}</strong><span>
            {formText.youCanAssignThemToA}
          </span>
        </div>
        <a class="ui-button" data-size="small" href="/next/">{formText.openLibrary}</a>
      </div>
    {/if}
    {#if recipe?.caveat}<p class="notice tool-caveat">{recipe.caveat}</p>{/if}
    {#if op === "microarray" && source?.file.coverage}
      <p class="source-note">{uiText("next.coverage.markerCaveat")}</p>
    {/if}
    {#if operation.destructive}<p class="notice tool-caveat">
        {formText.someOptionsCanRemoveExistingFiles}
      </p>{/if}
    {#if readiness}
      <ReferenceReadiness {...readiness} />
    {/if}
    <CompatibilityStrip
      {operation}
      roles={trio.map(({ name }) => name)}
      file={source?.file}
      revision={job}
      {hardware}
    />
    {#if essentials.length}
      <section class="sheet sheet-pad sheet-rows settings" aria-label={recipe?.title ?? formText.recipeOptions}>
        {#if recipe?.title}<h3>{recipe.title}</h3>{/if}
        {#if mode && modeValue}
          <ModeChooser {...mode} value={modeValue} change={chooseMode} disabled={inputsLocked} />
        {/if}
        {#each essentials as field (field.name)}
          {#if field.name === "region" && regionChooser}
            <RecipeRegion
              label={field.label}
              help={field.presentation?.help}
              value={regionValue}
              allowGene={regionGene}
              allowBed={Boolean(panelScope)}
              mode={regionMode}
              {allowWhole}
              error={errors[regionMode === "gene" ? "gene" : "region"]}
              choose={chooseRegion}
              disabled={inputsLocked}
              update={editRegion}
            />
            {#if panelScope && regionMode === "bed"}{@render control(panelScope)}{/if}
          {:else}
            {@render control(field)}
          {/if}
        {/each}
      </section>
    {/if}
    {#if offlineData || operation.params.properties.download}
      <p class="offline">{referenceText.toolOffline} <a href={offlineRefHref(op)}>{referenceText.manage}</a></p>
    {/if}
    {#if advanced.length}
      <details
        class="tool-disclosure"
        open={Boolean(sharedTrio) || advanced.some((field) => errors[field.name]) || undefined}
      >
        <summary><ChevronRight size={16} aria-hidden="true" /> {recipe?.more ?? formText.moreOptions}</summary>
        <div class="sheet sheet-pad sheet-rows settings">
          {#each advanced as field (field.name)}{@render control(field)}{/each}
        </div>
      </details>
    {/if}
    <div bind:this={preflightPanel} tabindex="-1">
      <ToolPreflightNotices
        bind:this={onlineNotices}
        {blocked}
        warning={eligibility.warning}
        {plan}
        yPerson={ySource?.person}
        yFile={ySource?.file}
        onlineFiles={onlineOnlyFiles}
        bind:confirmedKey={confirmedOnlineKey}
      />
      <Preflight {plan} {hardware} {operation} blocking={blockingDiagnostic} />
    </div>
    <section class="sticky-actions actionbar" aria-label={formText.toolActions}>
      {#if job}
        {#key job}<ToolRunStrip
            id={job}
            {op}
            {output}
            {slug}
            api={jobsApi}
            again={runAgain}
            edit={editInputs}
            person={library?.people.find(({ id }) => id === ySource?.person)}
            file={ySource?.file}
          />{/key}
      {:else}
        <ToolActionSummary
          status={phase === "starting"
            ? formText.starting
            : checking
              ? formText.checking
              : blocked || preflightError || (plan && !plan.ready) || (message && !incomplete)
                ? formText.blocked
                : plan?.ready
                  ? formText.ready
                  : incomplete
                    ? formText.incomplete
                    : formText.readyToCheck}
          {output}
          location={typeof outdir === "string" ? outdir : undefined}
          detail={blocked || message || incomplete || estimates || undefined}
          error={message}
          diagnostic={blockingDiagnostic ?? preflightError}
          {op}
        />
        <div class="actions">
          {#if pending}
            <button class="ui-button" type="button" disabled={phase !== "idle" || checking} onclick={recover}>
              {formText.findSubmittedJob}
            </button>
            {#if canReplay}<button
                class="ui-button"
                type="button"
                disabled={phase !== "idle" || checking || replayBlocked}
                onclick={replay}
              >
                {formText.resendWithTheSameJobId}
              </button>{/if}
          {:else}
            <button class="ui-button" type="submit" disabled={busy || checking || !!blocked}>
              {checking ? formText.checking : attempted ? formText.recheck : formText.checkInputs}
            </button>
            {#if dryRunAvailable}
              <button
                class="ui-button"
                type="button"
                disabled={!checked || busy || checking || !!blocked || Boolean(incomplete)}
                onclick={() => run(true)}
              >
                {formText.dryRun}
              </button>
            {/if}
            <button
              class="ui-button"
              data-kind="primary"
              type="button"
              aria-haspopup={operation.destructive ? "dialog" : undefined}
              disabled={!checked || busy || checking || !!blocked || Boolean(incomplete)}
              onclick={() => run()}
            >
              {phase === "starting" ? formText.starting : action}
            </button>
          {/if}
        </div>
      {/if}
    </section>
  </form>
  <DestructiveConfirmDialog
    {operation}
    pending={confirmPending}
    action={recipe?.action}
    {busy}
    cancel={() => (confirmPending = undefined)}
    confirm={() => void run(false, true)}
  />
{/if}

<style>
  .offline,
  .source-note {
    font-size: 13px;
    color: var(--c-text-3);
  }
  .source {
    margin: 12px 0 24px;
  }
  .source-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 9px;
    font-size: 13px;
  }
  .source-file {
    font: 12px var(--v2-mono, monospace);
    overflow-wrap: anywhere;
  }
  .source-fields {
    margin-top: 8px;
  }
  .source-list {
    list-style: none;
    margin: 8px 0;
    padding: 3px 12px;
  }
  .source-list li {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px 9px;
    font-size: 13px;
    padding: 5px 0;
  }
  .library-choose {
    display: grid;
    grid-template-columns: minmax(0, 0.62fr) minmax(0, 1fr);
    align-items: center;
    gap: 6px 18px;
    padding: 7px 0;
  }
  .library-choose label {
    font-weight: 600;
  }
  .settings {
    padding-block: var(--sp-2);
  }
  .settings h3 {
    margin: 6px 0 0;
  }
  .tool-caveat,
  form > .sheet:not(:first-child) {
    margin-top: 14px;
  }
  .tool-caveat {
    max-width: none;
  }
  .unassigned {
    justify-content: space-between;
    color: var(--c-info);
    background: var(--c-info-soft);
    border-color: var(--c-border-strong);
  }
  .unassigned a {
    text-decoration: none;
  }
  .actionbar {
    justify-content: space-between;
    margin-block-start: var(--sp-4);
    margin-inline: 0;
    padding-inline: var(--sp-4);
    box-shadow: none;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
  }
  @media (max-width: 650px) {
    .library-choose {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
