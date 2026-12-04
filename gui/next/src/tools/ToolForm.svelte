<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ArrowRight, ChevronRight } from "@lucide/svelte";
  import FieldControl from "./FieldControl.svelte";
  import Preflight from "./Preflight.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import { ApiError, describe, estimate, lookupJob, newJobId, start, system, type Capabilities, type Description, type Estimate } from "./api.ts";
  import { readerHref } from "./catalog.ts";
  import { compatibleFile, libraryChoices, primaryInputs, repairDraft, sourcePath } from "./context.ts";
  import { bytes, duration } from "./estimates.ts";
  import type { Library } from "../library.ts";
  import { collectParams, fieldType, incompatibleInputs, type Draft, type Params } from "./schema.ts";
  import { recipeErrors, recipeFor, regionErrors, resolveRows, scoresOp, trioErrors, type PresentedField, type RegionMode } from "./recipes.ts";
  import { referenceText } from "../references/strings.ts";
  import TrioSources from "./TrioSources.svelte";
  import RegionChoice from "./RegionChoice.svelte";
  import ReferenceReadiness from "./ReferenceReadiness.svelte";

  let { op, slug, library, person, file, repair, onSubmitted }: {
    op: string; slug: string; library?: Library; person: string | null; file: string | null; repair: string | null;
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
  let phase = $state<"idle" | "checking" | "starting" | "recovering">("idle");
  let pending = $state("");
  let pendingParams = $state<Params>();
  let canReplay = $state(false);
  let job = $state("");
  let dryRunJob = $state("");
  let selectedRegion = $state<RegionMode>();
  let sourceEditing = $state<boolean>();
  let sourceToggle = $state<HTMLButtonElement>();
  let initialized = false;
  let preflightPanel = $state<HTMLElement>();
  const controller = new AbortController();
  const recipe = $derived(recipeFor(op, slug));
  const dryRunAvailable = $derived(recipe?.dryRun && operation?.params.properties.dry_run
    && fieldType(operation.params.properties.dry_run) === "boolean");
  const rows = $derived(operation ? resolveRows(operation.params, recipe, op).filter(({ name }) => name !== "dry_run" || !dryRunAvailable) : []);
  const busy = $derived(phase !== "idle" || Boolean(pending));
  const primary = $derived(operation ? primaryInputs(op, operation.params)
    .filter(({ name }) => op !== "vcf/trio" || name === "proband") : []);
  const trio = $derived(rows.filter(({ name }) => recipe?.sourceRoles && Object.hasOwn(recipe.sourceRoles, name)));
  const sourceRows = $derived(op === "vcf/trio" ? [] : rows.filter(({ name }) =>
    primary.some((field) => field.name === name) || op === "align" && name === "r2"));
  const sourceFields = $derived(new Set([...sourceRows, ...trio].map(({ name }) => name)));
  const choices = $derived(libraryChoices(library, person).flatMap((entry) => {
    const field = primary.find(({ name }) => compatibleFile(entry.file, op, name));
    const path = sourcePath(entry.file);
    if (!field || !path) return [];
    const array = fieldType(field.schema) === "array";
    return array && /[\r\n]/.test(path) ? [] : [{ ...entry, field: field.name, path, array }];
  }));
  const sources = $derived(choices.filter(({ field, path, array }) => array
    ? String(drafts[field] ?? "").split(/\r?\n/).includes(path) : drafts[field] === path));
  const [source] = $derived(sources);
  const multipleSources = $derived(sources.filter((entry) => entry.array));
  const selectedPerson = $derived(library?.people.find(({ id }) => id === person));
  const resultHref = $derived(readerHref(op, job));
  const action = $derived(recipe?.action ?? "Start");
  const regionChooser = $derived(rows.some((field) => field.name === "region" && !field.advanced && !field.required
    && fieldType(field.schema) === "string"));
  const regionGene = $derived(regionChooser && rows.some((field) => field.name === "gene" && !field.advanced
    && !field.required && fieldType(field.schema) === "string"));
  const allowWhole = $derived(recipe?.wholeRegion !== false);
  const regionMode = $derived(selectedRegion ?? (drafts.gene && regionGene ? "gene"
    : drafts.region || !allowWhole ? "coordinates" : "whole"));
  const sharedTrio = $derived(trio.length && typeof drafts.proband === "string" && drafts.proband
    && (drafts.proband === drafts.mother || drafts.proband === drafts.father
      || (drafts.mother && drafts.mother === drafts.father)));
  const essentials = $derived(rows.filter((field) => !field.advanced && !sourceFields.has(field.name)
    && (!regionGene || field.name !== "gene")));
  const advanced = $derived(rows.filter((field) => field.advanced && !sourceFields.has(field.name)));
  const hasSourceError = $derived(sourceRows.some(({ name }) => errors[name]));
  const showSource = $derived(hasSourceError || (sourceEditing ?? !source));
  const outdir = $derived(drafts.outdir || drafts.output);
  const output = $derived((recipe?.output ?? "Operation output") +
    (drafts.reference_evidence !== "gvcf" ? "" : op === "vcf/call"
      ? " · SNPs and indels in a gVCF" : " · reference evidence (gVCF)"));
  const combined = $derived(op === scoresOp && slug === "scores");
  const scoreTracks = $derived(combined && typeof drafts.annotations === "string" ? drafts.annotations.split(",").filter(Boolean) : []);
  const offlineData = $derived(op !== "vcf/acmg" && (op.startsWith("vep/") || op.startsWith("vcf/") || ["align", "realign"].includes(op)));
  const extraMate = $derived(op === "align" && typeof drafts.r2 === "string" ? drafts.r2.split(/[/\\]/).at(-1) : "");
  const mateChoices = $derived(op === "align" ? libraryChoices(library, source?.person || person)
    .filter((entry) => entry.person === (source?.person ?? entry.person) && entry.file.id !== source?.file.id
      && compatibleFile(entry.file, op, "r2")) : []);

  async function load() {
    loadError = "";
    try {
      operation = await describe(op, controller.signal);
      const input = repairDraft(op, repair, operation.params);
      if (input) drafts[input.name] = input.value;
      if (op === scoresOp && slug === "scores") drafts.annotations = "";
    }
    catch (error) {
      if (!controller.signal.aborted) loadError = readable(error, "Could not load this tool.");
    }
  }

  onMount(() => {
    void load();
    void system(controller.signal).then((value) => { hardware = value; }).catch(() => {});
    return () => controller.abort();
  });

  function readable(error: unknown, fallback: string) {
    return error instanceof ApiError ? error.message : fallback;
  }

  $effect(() => {
    if (initialized || !library || !operation || !primary.length) return;
    initialized = true;
    const entry = file ? choices.find(({ file: candidate }) => candidate.id === file)
      : person && choices.length === 1 ? choices[0] : undefined;
    if (entry && !primary.some(({ name }) => Object.hasOwn(drafts, name))) {
      update(entry.field, entry.path);
    }
  });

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
    if (op === "vcf/chain-annotate" && name === "annotations" && typeof value === "string"
      && !value.split(",").includes("gtex") && drafts.pairs) {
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
      const incompatible = op === "score/pgs" && scoreSources.includes(name)
        ? scoreSources.filter((field) => field !== name) : incompatibleInputs(operation.params, name);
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
    checked = undefined;
    plan = undefined;
    message = "";
    job = "";
  }

  function chooseRegion(mode: RegionMode) {
    if (mode === regionMode) return;
    selectedRegion = mode;
    if (mode === "whole" || mode === "gene") drafts.region = "";
    if (regionGene && mode !== "gene") drafts.gene = "";
    delete errors.region;
    delete errors.gene;
    invalidateCheck();
  }

  async function preflight(event: SubmitEvent) {
    event.preventDefault();
    if (!operation || busy) return;
    const validated = collectParams(operation.params, drafts);
    if (Object.hasOwn(operation.params.properties, "network")) validated.params.network = "off";
    if (Object.hasOwn(operation.params.properties, "allow_large_download")) validated.params.allow_large_download = false;
    if (Object.hasOwn(operation.params.properties, "download")) validated.params.download = false;
    if (op === "vcf/acmg" && operation.params.properties.site_data?.enum?.includes("library")
      && validated.params.site_data !== "auto") validated.params.site_data = "library";
    errors = { ...validated.errors, ...recipeErrors(op, slug, operation.params, drafts),
      ...(regionChooser ? regionErrors(regionMode, drafts) : {}),
      ...(trio.length === 3 ? trioErrors(drafts) : {}) };
    plan = undefined;
    checked = undefined;
    message = "";
    if (Object.keys(errors).length) {
      message = "Check the highlighted fields before continuing.";
      await tick();
      const firstInvalid = Object.keys(errors)[0];
      document.getElementById(`tool-field-${firstInvalid}`)?.focus();
      return;
    }
    phase = "checking";
    try {
      plan = await estimate(op, validated.params, controller.signal);
      if (plan.ready) checked = validated.params;
      await tick();
      preflightPanel?.focus();
    } catch (error) {
      message = error instanceof ApiError && error.status === 404
        ? "This server does not offer preflight. Run this tool in Classic or update the server."
        : readable(error, "Could not check these settings. Try again.");
    } finally { phase = "idle"; }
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
    } finally { phase = "idle"; }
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
    } finally { phase = "idle"; }
  }

  async function run(dryRun = false) {
    if (!checked || busy || job) return;
    const id = newJobId();
    const params = dryRun ? { ...checked, dry_run: true } : checked;
    phase = "starting";
    message = "";
    try { submitted((await start(op, params, id)).id, params.dry_run === true); }
    catch (error) {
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
    } finally { phase = "idle"; }
  }

  function submitted(id: string, dryRun: boolean) {
    if (dryRun) dryRunJob = id;
    else job = id;
    onSubmitted?.(id);
  }

</script>

{#snippet control(field: PresentedField)}
  <FieldControl {field} {op} value={drafts[field.name]} error={errors[field.name]} disabled={busy}
    update={(value) => update(field.name, value)} />
{/snippet}

{#if loadError}
  <p role="alert">{loadError}</p><button type="button" class="tool-button" onclick={load}>Try again</button>
{:else if !operation}
  <p role="status">Loading tool options…</p>
{:else}
  <p class="summary">{recipe?.summary ?? "Configure the options supported by this server."}</p>
  {#if recipe}
    <details class="tool-disclosure">
      <summary><ChevronRight size={16} aria-hidden="true" /> What is this for?</summary>
      <p>{recipe.lesson}{#if recipe.topic} <a href={`#learn/${recipe.topic}`}>Read the lesson</a>{/if}</p>
    </details>
  {/if}
  <form onsubmit={preflight} novalidate>
    {#if sourceRows.length}
      <section class="source" aria-label="Source">
        <div class="source-line">
          {#if source}
            <span>For <strong>{source.name}</strong></span>
            <span class="source-kind">{source.file.tag}</span>
            <span class="source-file">{source.file.name}</span>
            {#if extraMate}<span class="source-file">{extraMate}</span>{/if}
            {#if sources.length > 1 && multipleSources.length < 2}<span>+{sources.length - 1} more</span>{/if}
          {:else}
            <span>{selectedPerson ? `For ${selectedPerson.name}` : "Choose the source for this recipe"}</span>
          {/if}
          <button bind:this={sourceToggle} type="button" class="source-change" disabled={busy || hasSourceError} aria-controls="tool-source-fields"
            aria-expanded={showSource} onclick={() => sourceEditing = !showSource}>
            {showSource ? "Hide source options" : "Change"}
          </button>
        </div>
        {#if multipleSources.length > 1}
          <ul class="sheet source-list" aria-label="Selected Library files">
            {#each multipleSources as entry (entry.file.id)}
              <li><strong>{entry.name}</strong><span class="source-kind">{entry.file.tag}</span>
                <span class="source-file">{entry.file.name}</span>{#if entry.file.build}<span>{entry.file.build}</span>{/if}</li>
            {/each}
          </ul>
        {/if}
        <div class="sheet settings source-fields" id="tool-source-fields" hidden={!showSource}>
          {#if choices.length}
            <div class="library-choose">
              <label for="tool-library-source">Library file</label>
              <select id="tool-library-source" class="tool-input" value={source?.file.id ?? ""} disabled={busy}
                onchange={(event) => chooseLibrary(event.currentTarget.value)}>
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
              <select id="tool-library-mate" class="tool-input" disabled={busy}
                value={mateChoices.find(({ file }) => sourcePath(file) === drafts.r2)?.file.id ?? ""}
                onchange={(event) => {
                  const entry = mateChoices.find(({ file }) => file.id === event.currentTarget.value);
                  update("r2", entry ? sourcePath(entry.file) ?? "" : "");
                }}>
                <option value="">Choose Read 2 (optional)</option>
                {#each mateChoices as item (item.file.id)}<option value={item.file.id}>{item.file.name}</option>{/each}
              </select>
            </div>
          {/if}
          {#each sourceRows as field (field.name)}{@render control(field)}{/each}
        </div>
        {#if file && !choices.some((item) => item.file.id === file)}<p class="source-note">The linked file is not available for this operation.</p>{/if}
      </section>
    {:else if trio.length && recipe?.sourceRoles}
      <TrioSources {library} fields={trio} roles={recipe.sourceRoles} {drafts} {errors} disabled={busy} {update} />
    {/if}
    {#if inputNotice}<p class="notice" role="status">{inputNotice}</p>{/if}
    {#if op === "align" && source && !source.person}
      <div class="notice tool-caveat unassigned">
        <div><strong>These reads are unassigned</strong><span>You can assign them to a person in the Library.</span></div>
        <a class="tool-button" href="#library">Open Library</a>
      </div>
    {/if}
    {#if recipe?.caveat}<p class="notice tool-caveat">{recipe.caveat}</p>{/if}
    {#if operation.destructive}<p class="notice tool-caveat">Some options can remove existing files. The server requires separate permission for those actions.</p>{/if}
    {#if combined}
      <ReferenceReadiness build={source?.file.build} scores={scoreTracks} />
    {:else if op === "vep/run"}
      <ReferenceReadiness build={typeof drafts.vep_assembly === "string" && drafts.vep_assembly || source?.file.build}
        engine={typeof drafts.engine === "string" ? drafts.engine : undefined}
        cache={typeof drafts.vep_cache === "string" ? drafts.vep_cache : undefined} />
    {/if}
    {#if essentials.length}
      <section class="sheet settings" aria-label={recipe?.title ?? "Recipe options"}>
        {#if recipe?.title}<h3>{recipe.title}</h3>{/if}
        {#if op === "vcf/deepvariant"}
          <div class="region-row">
            <div><strong>Engine</strong><small>Chosen by the local DeepVariant installation</small></div>
            <span>{hardware?.gpu && hardware.gpu !== "none" ? `Detected GPU: ${hardware.gpu}` : "Check inputs for tool and accelerator requirements"}</span>
          </div>
        {/if}
        {#each essentials as field (field.name)}
          {#if field.name === "region" && regionChooser}
            <div class="region-row">
              <div><strong id="tool-field-region-label">Region</strong><small id="tool-field-region-help">
                {field.presentation?.help ?? field.schema["x-ui-help"] ?? field.schema.description ?? "Choose which part of the genome to use."}
              </small></div>
              <RegionChoice id="tool-field-region" description="tool-field-region-help" region={drafts.region}
                gene={regionGene ? drafts.gene ?? "" : undefined} mode={regionMode} {allowWhole} error={errors[regionMode === "gene" ? "gene" : "region"]}
                choose={chooseRegion} disabled={busy} {update} />
            </div>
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
      <details class="tool-disclosure" open={Boolean(sharedTrio) || advanced.some((field) => errors[field.name]) || undefined}>
        <summary><ChevronRight size={16} aria-hidden="true" /> {recipe?.more ?? "More options"}</summary>
        <div class="sheet settings">{#each advanced as field (field.name)}{@render control(field)}{/each}</div>
      </details>
    {/if}
    <div bind:this={preflightPanel} tabindex="-1">
      <Preflight {plan} {hardware} {operation} />
    </div>
    <div class="actionbar">
      <div>
        <strong>{job ? "Submission recorded" : plan
          ? `${duration(plan)} · ${bytes(plan.memory_bytes)} peak RAM · ${bytes(plan.output_bytes)} output`
          : "Time and space: check inputs"}</strong>
        <span>{output}{#if outdir && typeof outdir === "string"} · {outdir}{/if}</span>
        {#if message || plan}<span>{message || (plan?.ready ? "Estimates are not reservations." : "Review preflight before starting.")}</span>{/if}
        {#if message}<span class="visually-hidden" role="alert">{message}</span>{/if}
      </div>
      <div class="actions">
        {#if job}
          {#if resultHref}
            <a class="primary" href={resultHref}>Open tool result <ArrowRight size={16} aria-hidden="true" /></a>
          {/if}
        {:else if pending}
          <button class="tool-button" type="button" disabled={phase !== "idle"} onclick={recover}>Find submitted job</button>
          {#if canReplay}<button class="tool-button" type="button" onclick={replay}>Resend with the same job ID</button>{/if}
        {:else}
          <button class="tool-button" type="submit" disabled={busy}>{phase === "checking" ? "Checking…" : plan ? "Check again" : "Check inputs"}</button>
          {#if dryRunAvailable}
            <button class="tool-button" type="button" disabled={!checked || busy} onclick={() => run(true)}>Dry run</button>
          {/if}
          <button class="primary" type="button" disabled={!checked || busy} onclick={() => run()}>{phase === "starting" ? "Starting…" : action}</button>
        {/if}
      </div>
    </div>
  </form>
  {#if dryRunJob}{#key dryRunJob}<JobReceipt id={dryRunJob} {op} dryRun />{/key}{/if}
  {#if job}<JobReceipt id={job} {op} />{/if}
{/if}

<style>
  .summary { margin: 0 0 10px; color: var(--c-text-2); }
  .offline, .source-note { font-size: 13px; color: var(--c-text-3); }
  .source { margin: 12px 0 24px; }
  .source-line { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 9px; font-size: 13px; }
  .source-kind { padding: 0 5px; border: 1px solid var(--c-border-strong); border-radius: 5px; font-size: 10px; font-weight: 650; text-transform: uppercase; }
  .source-file { font: 12px var(--v2-mono, monospace); overflow-wrap: anywhere; }
  .source-change { border: 0; background: transparent; padding: 3px 8px; color: var(--c-text-2); font: inherit; font-weight: 650; }
  .source-change:not(:disabled):hover { text-decoration: underline; }
  .source-fields { margin-top: 8px; }
  .source-list { list-style: none; margin: 8px 0; padding: 3px 12px; }
  .source-list li { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 9px; font-size: 13px; padding: 5px 0; }
  .source-list li + li { border-top: 1px solid var(--c-border); }
  .library-choose { display: grid; grid-template-columns: minmax(0, .62fr) minmax(0, 1fr); align-items: center; gap: 6px 18px; padding: 7px 0; }
  .library-choose label { font-weight: 600; }
  .settings { padding: 7px 16px; border-radius: var(--v2-r-lg); }
  .settings h3 { margin: 6px 0 0; }
  .tool-caveat, form > .sheet:not(:first-child) { margin-top: 14px; }
  .tool-caveat { max-width: none; }
  .unassigned { justify-content: space-between; color: var(--c-info); background: var(--c-info-soft); border-color: var(--c-border-strong); }
  .unassigned a { text-decoration: none; }
  .settings :global(.field + .field) { border-top: 1px solid var(--c-border); }
  .region-row { display: grid; grid-template-columns: minmax(0, .62fr) minmax(0, 1fr); align-items: center; gap: 8px 18px; padding: 12px 0; }
  .region-row small { display: block; color: var(--c-text-3); }
  .settings > .region-row:not(:first-child), .settings .region-row + :global(.field) { border-top: 1px solid var(--c-border); }
  .actionbar { position: sticky; z-index: 1; bottom: 0; background: var(--c-surface); border-block-start: 1px solid var(--c-border); display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 14px; padding: 12px 0; margin: 18px 0 0 calc(-1 * (var(--tool-catalog-width, 0px) + var(--tool-gap, 0px))); }
  .actionbar > div:first-child { flex: 1 1 230px; overflow-wrap: anywhere; }
  .actionbar strong { font-variant-numeric: tabular-nums; }
  .actionbar span { display: block; color: var(--c-text-3); font-size: 13px; }
  .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .actions button { min-height: 38px; }
  @media (max-width: 850px) { .actionbar { margin-inline-start: 0; } }
  @media (max-width: 650px) { .library-choose, .region-row { grid-template-columns: minmax(0, 1fr); } }
</style>
