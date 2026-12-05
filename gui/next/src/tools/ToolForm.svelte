<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ChevronRight } from "@lucide/svelte";
  import FieldControl from "./FieldControl.svelte";
  import Preflight from "./Preflight.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import {
    ApiError,
    describe,
    estimate,
    lookupJob,
    newJobId,
    start,
    system,
    type Capabilities,
    type Description,
    type Estimate,
  } from "./api.ts";
  import { maternalTool, yDnaEligibility } from "../sample-sex.ts";
  import { compatibleFile, libraryChoices, primaryInputs, repairDraft, repairTarget, sourcePath } from "./context.ts";
  import { estimateSummary } from "./estimates.ts";
  import type { Library } from "../library.ts";
  import {
    collectParams,
    fieldType,
    groupedFields,
    incompatibleInputs,
    pathField,
    type Draft,
    type Params,
  } from "./schema.ts";
  import {
    recipeErrors,
    recipeFor,
    regionErrors,
    resolveRows,
    scoresOp,
    trioErrors,
    type PresentedField,
    type RegionMode,
  } from "./recipes.ts";
  import { referenceText } from "../references/strings.ts";
  import TrioSources from "./TrioSources.svelte";
  import RegionChoice from "./RegionChoice.svelte";
  import ReferenceReadiness from "./ReferenceReadiness.svelte";
  import MultiSources from "./MultiSources.svelte";
  import LibraryPedigree from "./LibraryPedigree.svelte";
  import { isVariantInput, linkedSources, sourceRule, syncSourcesUrl, type PickedSource } from "./multi-sources.ts";
  import { libraryPedigree } from "./pedigree.ts";
  import { localPath } from "../guided/operations.ts";
  import ToolRunStrip from "./ToolRunStrip.svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { onDependencyRecheck } from "../settings/dependency-route.ts";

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
  let plan = $state<Estimate>();
  let checked = $state<Params>();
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
  let pending = $state("");
  let pendingParams = $state<Params>();
  let canReplay = $state(false);
  let job = $state("");
  let dryRunJob = $state("");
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
  const controller = new AbortController();
  const recipe = $derived(recipeFor(op, slug));
  const multi = $derived(operation && sourceRule(op, operation.params));
  const familyOption = $derived(op === "qc/relate" && operation?.params.properties.pedigree_records);
  const requirePair = $derived(op === "qc/relate" && operation?.params.properties.require_pair);
  const family = $derived(libraryPedigree(library?.people ?? [], multiSelected));
  const hiddenFields = $derived(
    new Set([
      ...(multi ? [multi.field, ...(multi.primary ? [multi.primary, "input"] : [])] : []),
      ...(familyOption ? ["pedigree_records", ...(useLibraryPed ? ["ped"] : [])] : []),
      ...(requirePair ? ["require_pair"] : []),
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
  const sourceRows = $derived(
    op === "vcf/trio"
      ? []
      : rows.filter(({ name }) => primary.some((field) => field.name === name) || (op === "align" && name === "r2"))
  );
  const sourceFields = $derived(new Set([...sourceRows, ...trio].map(({ name }) => name)));
  const choices = $derived(
    libraryChoices(library, person).flatMap((entry) => {
      const field = primary.find(({ name }) => compatibleFile(entry.file, op, name));
      const path = sourcePath(entry.file);
      if (!field || !path) return [];
      const array = fieldType(field.schema) === "array";
      return array && /[\r\n]/.test(path) ? [] : [{ ...entry, field: field.name, path, array }];
    })
  );
  const sources = $derived(
    choices.filter(({ field, path, array }) =>
      array
        ? String(drafts[field] ?? "")
            .split(/\r?\n/)
            .includes(path)
        : drafts[field] === path
    )
  );
  const [source] = $derived(sources);
  const multipleSources = $derived(sources.filter((entry) => entry.array));
  const selectedPerson = $derived(library?.people.find(({ id }) => id === person));
  const action = $derived(recipe?.action ?? "Start");
  const regionChooser = $derived(
    rows.some(
      (field) => field.name === "region" && !field.advanced && !field.required && fieldType(field.schema) === "string"
    )
  );
  const regionGene = $derived(
    regionChooser &&
      rows.some(
        (field) => field.name === "gene" && !field.advanced && !field.required && fieldType(field.schema) === "string"
      )
  );
  const panelScope = $derived(
    regionChooser && recipe?.bedScope ? rows.find((field) => field.name === "bed" && !field.advanced) : undefined
  );
  const allowWhole = $derived(recipe?.wholeRegion !== false);
  const regionMode = $derived(
    selectedRegion ??
      (panelScope && drafts.bed
        ? "bed"
        : drafts.gene && regionGene
          ? "gene"
          : drafts.region || !allowWhole
            ? "coordinates"
            : "whole")
  );
  const regionValue = $derived(
    regionMode === "chromosomes" ? chromosomeDraft : regionMode === "gene" ? drafts.gene : drafts.region
  );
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
        !sourceFields.has(field.name) &&
        (!regionGene || field.name !== "gene") &&
        field.name !== panelScope?.name
    )
  );
  const advanced = $derived(rows.filter((field) => field.advanced && !sourceFields.has(field.name)));
  const hasSourceError = $derived(sourceRows.some(({ name }) => errors[name]));
  const showSource = $derived(hasSourceError || (sourceEditing ?? !source));
  const outdir = $derived(drafts.outdir || drafts.output);
  const output = $derived(
    (recipe?.output ?? "Operation output") +
      (drafts.reference_evidence !== "gvcf"
        ? ""
        : op === "vcf/call"
          ? " · SNPs and indels in a gVCF"
          : " · reference evidence (gVCF)")
  );
  const combined = $derived(op === scoresOp && slug === "scores");
  const scoreTracks = $derived(
    combined && typeof drafts.annotations === "string" ? drafts.annotations.split(",").filter(Boolean) : []
  );
  const offlineData = $derived(
    op !== "vcf/acmg" && (op.startsWith("vep/") || op.startsWith("vcf/") || ["align", "realign"].includes(op))
  );
  const extraMate = $derived(op === "align" && typeof drafts.r2 === "string" ? drafts.r2.split(/[/\\]/).at(-1) : "");
  const mateChoices = $derived(
    op === "align"
      ? libraryChoices(library, source?.person || person).filter(
          (entry) =>
            entry.person === (source?.person ?? entry.person) &&
            entry.file.id !== source?.file.id &&
            compatibleFile(entry.file, op, "r2")
        )
      : []
  );
  const validation = $derived(operation && prepareCheck(operation));
  const nonlocalDraft = $derived(validation?.paths.some((path) => !localPath(path)));
  const ySource = $derived(
    libraryChoices(library, null).find(({ file }) => sourcePath(file) === validation?.params.input)
  );
  const eligibility = $derived(yDnaEligibility(op, ySource?.file, drafts.force === true));
  const blocked = $derived(eligibility.blocked);
  const blockingDiagnostic = $derived(plan?.diagnostics.find(({ severity }) => severity === "error"));
  const fix = $derived(
    plan?.diagnostics
      .filter(({ severity }) => severity === "error")
      .map((item) => repairTarget(item, op))
      .find(Boolean)
  );
  const incomplete = $derived(validation && Object.values(validation.problems)[0]);
  const estimates = $derived(plan && estimateSummary(plan));
  async function load() {
    loadError = "";
    try {
      operation = await describe(op, controller.signal);
      Object.assign(drafts, repairDraft(op, repair, operation.params));
      if (op === scoresOp && slug === "scores") drafts.annotations = "";
    } catch (error) {
      if (!controller.signal.aborted) loadError = readable(error, "Could not load this tool.");
    }
  }
  onMount(() => {
    onDependencyRecheck(controller.signal, () => {
      if (validation && !job && !busy) void checkInputs(validation, false);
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
  function readable(error: unknown, fallback: string) {
    return error instanceof ApiError ? error.message : fallback;
  }
  $effect(() => {
    if (initialized || !library || !operation || !primary.length) return;
    initialized = true;
    const entry = file
      ? choices.find(({ file: candidate }) => candidate.id === file)
      : person && choices.length === 1
        ? choices[0]
        : undefined;
    if (entry && !primary.some(({ name }) => Object.hasOwn(drafts, name))) {
      update(entry.field, entry.path);
    }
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
    if (recipe?.sourceRoles && Object.hasOwn(recipe.sourceRoles, name) && drafts[name] !== value) {
      const sampleField = `${name}_sample`;
      drafts[sampleField] = "";
      delete errors[sampleField];
    }
    if (
      op === "vcf/chain-annotate" &&
      name === "annotations" &&
      typeof value === "string" &&
      !value.split(",").includes("gtex") &&
      drafts.pairs
    ) {
      drafts.pairs = "";
      delete errors.pairs;
    }
    if (op === "align" && name === "r1" && drafts.r1 && drafts.r1 !== value && drafts.r2) {
      drafts.r2 = "";
      delete errors.r2;
      inputNotice = "Read 2 was cleared when you changed Read 1. Choose the matching mate if these reads are paired.";
    }
    if (operation && (value === true || (typeof value === "string" && value.trim()))) {
      const scoreSources = ["trait", "pgs_id", "pgs_ids", "scoring_file"];
      const incompatible =
        op === "score/pgs" && scoreSources.includes(name)
          ? scoreSources.filter((field) => field !== name)
          : incompatibleInputs(operation.params, name);
      if (incompatible.length) {
        const cleared = incompatible.flatMap((name) => {
          const field = rows.find((row) => row.name === name);
          return field && drafts[name] ? [field] : [];
        });
        for (const field of cleared) {
          drafts[field.name] = "";
          delete errors[field.name];
        }
        if (cleared.length) {
          const label = rows.find((field) => field.name === name)?.label ?? name;
          inputNotice = `Cleared ${cleared.map((field) => field.label).join(", ")} when you chose ${label}.`;
        }
      }
    }
    drafts[name] = value;
    delete errors[name];
    invalidateCheck();
  }

  function invalidateCheck() {
    cancelCheck();
    checked = undefined;
    plan = undefined;
    message = "";
    job = "";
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

  function editRegion(value: string) {
    if (regionMode === "chromosomes") {
      chromosomeDraft = value;
      delete errors.region;
      invalidateCheck();
    } else if (regionMode === "coordinates" || regionMode === "gene") {
      update(regionMode === "gene" ? "gene" : "region", value);
    }
  }

  function activeDrafts() {
    const values = { ...drafts };
    if (multi) {
      const paths = multiSelected.map(({ path }) => path);
      if (multi.primary) values[multi.primary] = paths.shift() ?? "";
      values[multi.field] = paths.join("\n");
    }
    if (familyOption && useLibraryPed) {
      delete values.ped;
      values.pedigree_records = family.map(({ record }) => record).join("\n");
    }
    if (!regionChooser) return values;
    delete values.region;
    if (regionGene) delete values.gene;
    if (panelScope) delete values.bed;
    if (regionMode === "bed") values.bed = drafts.bed ?? "";
    else if (regionMode === "gene") values.gene = drafts.gene ?? "";
    else if (regionMode !== "whole") values.region = regionValue ?? "";
    return values;
  }

  function prepareCheck(details: Description) {
    const values = activeDrafts();
    const validated = collectParams(details.params, values);
    const fields = groupedFields(details.params)
      .flatMap(({ fields }) => fields)
      .filter(pathField);
    const paths = fields.flatMap(({ name }) =>
      [validated.params[name]].flat().filter((value): value is string => typeof value === "string")
    );
    if (Object.hasOwn(details.params.properties, "network")) validated.params.network = "off";
    if (Object.hasOwn(details.params.properties, "allow_large_download")) validated.params.allow_large_download = false;
    if (Object.hasOwn(details.params.properties, "download")) validated.params.download = false;
    if (requirePair) validated.params.require_pair = true;
    if (
      op === "vcf/acmg" &&
      details.params.properties.site_data?.enum?.includes("library") &&
      validated.params.site_data !== "auto"
    )
      validated.params.site_data = "library";
    const problems = {
      ...validated.errors,
      ...recipeErrors(op, slug, details.params, values),
      ...(regionChooser ? regionErrors(regionMode, values) : {}),
      ...(trio.length === 3 ? trioErrors(values) : {}),
    };
    if (op === "vcf/bgzf" && repair && values.new_copy !== true && !validated.params.output) {
      problems.output = "Choose a new output file for the compressed copy.";
    }
    const jointVcf = requirePair && multiSelected.length === 1 && isVariantInput(multiSelected[0].path);
    if (multi && multiSelected.length < multi.minimum && !jointVcf) {
      if (multi.primary) delete problems[multi.primary];
      problems[multi.field] =
        op === "qc/relate"
          ? "Select at least two samples, or one sample and a .somalier sketch."
          : multi.minimum === 1
            ? "Select at least one file or folder."
            : "Select at least two files.";
    }
    if (
      op === "analyze/comprehensive" &&
      multi &&
      source?.person &&
      multiSelected.some((entry) => entry.person && entry.person.id !== source.person)
    ) {
      problems[multi.field] = "Choose variant calls from the same person as the alignment.";
    }
    return {
      params: validated.params,
      problems,
      paths,
      entered: Object.values(values).some((value) => typeof value === "boolean" || Boolean(value.trim())),
    };
  }

  $effect(() => {
    const candidate = validation;
    if (!candidate?.entered || Object.keys(candidate.problems).length || blocked || nonlocalDraft) return;
    checkTimer = setTimeout(() => {
      if (!busy && !job && !controller.signal.aborted) void checkInputs(candidate, false);
    }, 400);
    return () => clearTimeout(checkTimer);
  });

  async function preflight(event: SubmitEvent) {
    event.preventDefault();
    if (!validation || busy || blocked) return;
    await checkInputs(validation, true);
  }

  async function checkInputs(candidate: ReturnType<typeof prepareCheck>, manual: boolean) {
    cancelCheck();
    errors = candidate.problems;
    plan = undefined;
    checked = undefined;
    message = "";
    if (Object.keys(candidate.problems).length) {
      message = "Check the highlighted fields before continuing.";
      await tick();
      const firstInvalid = Object.keys(candidate.problems)[0];
      document.getElementById(`tool-field-${firstInvalid}`)?.focus();
      return;
    }
    const token = checkToken;
    const request = (checkRequest = new AbortController());
    checking = true;
    attempted = true;
    try {
      const result = await estimate(op, candidate.params, request.signal);
      if (token !== checkToken) return;
      plan = result;
      if (result.ready) checked = candidate.params;
      if (manual) {
        await tick();
        if (token === checkToken) preflightPanel?.focus();
      }
    } catch (error) {
      if (token !== checkToken) return;
      message =
        error instanceof ApiError && error.status === 404
          ? "This server does not offer preflight. Run this tool in Classic or update the server."
          : readable(error, "Could not check these settings. Try again.");
    } finally {
      if (token === checkToken) checking = false;
    }
  }

  async function recover() {
    if (!pending) return;
    phase = "recovering";
    canReplay = false;
    try {
      submitted((await lookupJob(pending)).id, pendingParams?.dry_run === true);
      pending = "";
      pendingParams = undefined;
      message = "";
    } catch (error) {
      canReplay = error instanceof ApiError && error.code === "unknown_job";
      message = canReplay
        ? "The server has not recorded this job. You can resend it with the original ID."
        : "Could not confirm the job. Check its status before trying another run.";
    } finally {
      phase = "idle";
    }
  }

  async function replay() {
    if (!pending || !pendingParams || !canReplay || phase !== "idle") return;
    phase = "starting";
    canReplay = false;
    try {
      submitted((await start(op, pendingParams, pending)).id, pendingParams.dry_run === true);
      pending = "";
      pendingParams = undefined;
      message = "";
    } catch {
      await recover();
    } finally {
      phase = "idle";
    }
  }

  async function run(dryRun = false) {
    if (!checked || busy || checking || blocked || job) return;
    const id = newJobId();
    const params = dryRun ? { ...checked, dry_run: true } : checked;
    phase = "starting";
    message = "";
    try {
      submitted((await start(op, params, id)).id, params.dry_run === true);
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
        message = error.message;
        if (params.dry_run !== true) {
          checked = undefined;
          plan = undefined;
        }
      } else {
        pending = id;
        pendingParams = params;
        await recover();
      }
    } finally {
      phase = "idle";
    }
  }

  function submitted(id: string, dryRun: boolean) {
    if (dryRun) dryRunJob = id;
    else job = id;
    onSubmitted?.(id);
  }

  function editInputs() {
    invalidateCheck();
    if (validation && !incomplete && !blocked) void checkInputs(validation, false);
  }

  function runAgain() {
    if (!checked) return editInputs();
    job = "";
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
  <button type="button" class="ui-button" onclick={load}>Try again</button>
{:else if !operation}
  <p role="status">Loading tool options…</p>
{:else}
  <p class="summary">{recipe?.summary ?? "Configure the options supported by this server."}</p>
  {#if recipe}
    <details class="tool-disclosure">
      <summary><ChevronRight size={16} aria-hidden="true" /> What is this for?</summary>
      <p>
        {recipe.lesson}{#if recipe.topic}
          <a href={`#learn/${recipe.topic}`}>Read the lesson</a>{/if}
      </p>
    </details>
  {/if}
  {#if dryRunJob}{#key dryRunJob}<JobReceipt id={dryRunJob} {op} dryRun />{/key}{/if}
  <form onsubmit={preflight} novalidate>
    {#if sourceRows.length}
      <section class="source" aria-label="Source">
        <div class="source-line">
          {#if source}
            <span>For <strong>{source.name}</strong></span>
            <span class="tag">{source.file.tag}</span>
            <span class="source-file">{source.file.name}</span>
            {#if extraMate}<span class="source-file">{extraMate}</span>{/if}
            {#if sources.length > 1 && multipleSources.length < 2}<span>+{sources.length - 1} more</span>{/if}
          {:else}
            <span>{selectedPerson ? `For ${selectedPerson.name}` : "Choose the source for this recipe"}</span>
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
            {showSource ? "Hide source options" : "Change"}
          </button>
        </div>
        {#if multipleSources.length > 1}
          <ul class="sheet sheet-rows source-list" aria-label="Selected Library files">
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
              <label for="tool-library-source">Library file</label>
              <select
                id="tool-library-source"
                class="tool-input"
                value={source?.file.id ?? ""}
                disabled={inputsLocked}
                onchange={(event) => chooseLibrary(event.currentTarget.value)}
              >
                <option value="">Choose a file or browse below</option>
                {#each choices as item (item.file.id)}
                  <option value={item.file.id}>{item.name} · {item.file.name} ({item.file.tag})</option>
                {/each}
              </select>
            </div>
          {:else}<p class="source-note">No compatible Library files. Browse an allowed folder below.</p>{/if}
          {#if mateChoices.length}
            <div class="library-choose">
              <label for="tool-library-mate">Paired read</label>
              <select
                id="tool-library-mate"
                class="tool-input"
                disabled={inputsLocked}
                value={mateChoices.find(({ file }) => sourcePath(file) === drafts.r2)?.file.id ?? ""}
                onchange={(event) => {
                  const entry = mateChoices.find(({ file }) => file.id === event.currentTarget.value);
                  update("r2", entry ? (sourcePath(entry.file) ?? "") : "");
                }}
              >
                <option value="">Choose Read 2 (optional)</option>
                {#each mateChoices as item (item.file.id)}<option value={item.file.id}>{item.file.name}</option>{/each}
              </select>
            </div>
          {/if}
          {#each sourceRows as field (field.name)}{@render control(field)}{/each}
        </div>
        {#if file && !choices.some((item) => item.file.id === file) && !multiSelected.some((entry) => entry.file?.id === file)}
          <p class="source-note">The linked file is not available for this operation.</p>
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
    {#if op === "align" && source && !source.person}
      <div class="notice tool-caveat unassigned">
        <div>
          <strong>These reads are unassigned</strong><span>You can assign them to a person in the Library.</span>
        </div>
        <a class="ui-button" data-size="small" href="#library">Open Library</a>
      </div>
    {/if}
    {#if recipe?.caveat}<p class="notice tool-caveat">{recipe.caveat}</p>{/if}
    {#if operation.destructive}<p class="notice tool-caveat">
        Some options can remove existing files. The server requires separate permission for those actions.
      </p>{/if}
    {#if combined}
      <ReferenceReadiness build={source?.file.build} scores={scoreTracks} />
    {:else if op === "vep/run"}
      <ReferenceReadiness
        build={(typeof drafts.vep_assembly === "string" && drafts.vep_assembly) || source?.file.build}
        engine={typeof drafts.engine === "string" ? drafts.engine : undefined}
        cache={typeof drafts.vep_cache === "string" ? drafts.vep_cache : undefined}
      />
    {/if}
    {#if essentials.length}
      <section class="sheet sheet-pad sheet-rows settings" aria-label={recipe?.title ?? "Recipe options"}>
        {#if recipe?.title}<h3>{recipe.title}</h3>{/if}
        {#if op === "vcf/deepvariant"}
          <div class="region-row">
            <div><strong>Engine</strong><small>Chosen by the local DeepVariant installation</small></div>
            <span>
              {hardware?.gpu && hardware.gpu !== "none"
                ? `Detected GPU: ${hardware.gpu}`
                : "Check inputs for tool and accelerator requirements"}
            </span>
          </div>
        {/if}
        {#each essentials as field (field.name)}
          {#if field.name === "region" && regionChooser}
            <div class="region-row">
              <div>
                <strong id="tool-field-region-label">Region</strong><small id="tool-field-region-help">
                  {field.presentation?.help}
                </small>
              </div>
              <RegionChoice
                id="tool-field-region"
                description="tool-field-region-help"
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
            </div>
            {#if panelScope && regionMode === "bed"}{@render control(panelScope)}{/if}
          {:else}
            {@render control(field)}
          {/if}
        {/each}
      </section>
    {/if}
    {#if offlineData || operation.params.properties.download}
      <p class="offline">{referenceText.toolOffline} <a href="#references">{referenceText.manage}</a></p>
    {/if}
    {#if advanced.length}
      <details
        class="tool-disclosure"
        open={Boolean(sharedTrio) || advanced.some((field) => errors[field.name]) || undefined}
      >
        <summary><ChevronRight size={16} aria-hidden="true" /> {recipe?.more ?? "More options"}</summary>
        <div class="sheet sheet-pad sheet-rows settings">
          {#each advanced as field (field.name)}{@render control(field)}{/each}
        </div>
      </details>
    {/if}
    <div bind:this={preflightPanel} tabindex="-1">
      {#if blocked}
        <aside class="notice" role="status">
          <div>
            <strong>Y-DNA analysis is unavailable</strong>
            <p>{blocked}</p>
          </div>
          <a class="ui-button" data-size="small" href={maternalTool(ySource?.person, ySource?.file.id)}>
            Use mtDNA instead
          </a>
        </aside>
      {:else if eligibility.warning && !plan?.diagnostics.some(({ code }) => code === "y_sex_forced")}
        <p role="status">{eligibility.warning}</p>
      {/if}
      <Preflight {plan} {hardware} {operation} {blockingDiagnostic} />
    </div>
    <section class="sticky-actions actionbar" aria-label="Tool actions">
      {#if job}
        {#key job}<ToolRunStrip
            id={job}
            {op}
            {output}
            api={jobsApi}
            again={runAgain}
            edit={editInputs}
            person={library?.people.find(({ id }) => id === ySource?.person)}
            file={ySource?.file}
          />{/key}
      {:else}
        <div class="action-summary">
          <strong role="status">
            {phase === "starting"
              ? "Starting…"
              : checking
                ? "Checking…"
                : blocked || (plan && !plan.ready) || (message && !incomplete)
                  ? "Blocked"
                  : plan?.ready
                    ? "Ready"
                    : incomplete
                      ? "Incomplete"
                      : "Ready to check"}
          </strong>
          <span>{output}{outdir && typeof outdir === "string" ? ` · ${outdir}` : ""}</span>
          {#if blocked || blockingDiagnostic?.message || incomplete || message || estimates}
            <span>{blocked || blockingDiagnostic?.message || message || incomplete || estimates}</span>
          {/if}
          {#if message}<span class="visually-hidden" role="alert">{message}</span>{/if}
        </div>
        <div class="actions">
          {#if pending}
            <button class="ui-button" type="button" disabled={phase !== "idle"} onclick={recover}>
              Find submitted job
            </button>
            {#if canReplay}<button class="ui-button" type="button" onclick={replay}>
                Resend with the same job ID
              </button>{/if}
          {:else}
            {#if fix}<a class="ui-button" href={fix.href} onclick={fix.remember}>{fix.label}</a>{/if}
            <button class="ui-button" type="submit" disabled={busy || checking || !!blocked}>
              {checking ? "Checking…" : attempted ? "Recheck" : "Check inputs"}
            </button>
            {#if dryRunAvailable}
              <button
                class="ui-button"
                type="button"
                disabled={!checked || busy || checking || !!blocked}
                onclick={() => run(true)}
              >
                Dry run
              </button>
            {/if}
            <button
              class="ui-button"
              data-kind="primary"
              type="button"
              disabled={!checked || busy || checking || !!blocked}
              onclick={() => run()}
            >
              {phase === "starting" ? "Starting…" : action}
            </button>
          {/if}
        </div>
      {/if}
    </section>
  </form>
{/if}

<style>
  .summary {
    margin: 0 0 10px;
    color: var(--c-text-2);
  }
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
  .region-row {
    display: grid;
    grid-template-columns: minmax(0, 0.62fr) minmax(0, 1fr);
    align-items: center;
    gap: 8px 18px;
    padding: 12px 0;
  }
  .region-row small {
    display: block;
    color: var(--c-text-3);
  }
  .actionbar {
    justify-content: space-between;
    margin-block-start: var(--sp-4);
    margin-inline: 0;
    padding-inline: var(--sp-3);
    box-shadow: none;
  }
  .action-summary {
    flex: 1 1 210px;
    overflow-wrap: anywhere;
  }
  .actionbar strong {
    font-variant-numeric: tabular-nums;
  }
  .action-summary span {
    display: block;
    color: var(--c-text-3);
    font-size: 13px;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  @media (max-width: 650px) {
    .library-choose,
    .region-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
