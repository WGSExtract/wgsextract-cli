<script lang="ts">
  import { onMount, tick } from "svelte";
  import { ArrowRight, ChevronRight, Play } from "@lucide/svelte";
  import FieldControl from "./FieldControl.svelte";
  import Preflight from "./Preflight.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import { ApiError, describe, estimate, lookupJob, newJobId, start, system, type Capabilities, type Description, type Estimate } from "./api.ts";
  import { pilotBasics, pilotCopy, readerHref } from "./catalog.ts";
  import { compatibleFile, libraryChoices, primaryInputs, repairDraft, sourcePath } from "./context.ts";
  import { bytes, duration } from "./estimates.ts";
  import type { Library } from "../library.ts";
  import { collectParams, fieldType, groupedFields, incompatibleInputs, type Draft, type Params } from "./schema.ts";
  import { referenceText } from "../references/strings.ts";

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
  let canReplay = $state(false);
  let job = $state("");
  let chosen = $state("");
  let initialized = false;
  let preflightPanel = $state<HTMLElement>();
  const controller = new AbortController();
  const localControls = new Set(["network", "allow_large_download", "download"]);
  const basics = $derived(pilotBasics[op]);
  const groups = $derived(operation ? groupedFields(operation.params)
    .map((group) => ({ ...group, fields: group.fields.filter((field) => !localControls.has(field.name))
      .map((field) => basics && !field.required && !basics.includes(field.name) ? { ...field, advanced: true } : field) }))
    .filter((group) => group.fields.length) : []);
  const busy = $derived(phase !== "idle" || Boolean(pending));
  const primary = $derived(operation ? primaryInputs(op, operation.params) : []);
  const choices = $derived(libraryChoices(library, person).flatMap((entry) => {
    const field = primary.find(({ name }) => compatibleFile(entry.file, op, name));
    const path = sourcePath(entry.file);
    if (!field || !path) return [];
    const array = fieldType(field.schema) === "array";
    return array && /[\r\n]/.test(path) ? [] : [{ ...entry, field: field.name, path, array }];
  }));
  const source = $derived(choices.find(({ file, field, path }) => file.id === chosen && drafts[field] === path));
  const selectedPerson = $derived(library?.people.find(({ id }) => id === person));
  const resultHref = $derived(readerHref(op, job));
  const action = $derived(slug === "align" ? "Start aligning" : slug === "file-info" ? "Inspect file" : "Start");
  const advanced = $derived(groups.flatMap(({ fields }) => fields.filter((field) => field.advanced)));
  const explain = $derived(pilotCopy[slug]);

  async function load() {
    loadError = "";
    try {
      operation = await describe(op, controller.signal);
      const input = repairDraft(op, repair, operation.params);
      if (input) drafts[input.name] = input.value;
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
      chosen = entry.file.id;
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
    if (previous && !previous.array && previous.field !== picked?.field && drafts[previous.field] === previous.path) {
      update(previous.field, "");
    }
    chosen = id;
  }

  function update(name: string, value: Draft) {
    if (operation && (value === true || (typeof value === "string" && value.trim()))) {
      const incompatible = incompatibleInputs(operation.params, name);
      if (incompatible.length) {
        const fields = groups.flatMap((group) => group.fields);
        const cleared = fields.filter((field) => incompatible.includes(field.name) && drafts[field.name]);
        for (const field of cleared) {
          drafts[field.name] = "";
          delete errors[field.name];
        }
        if (cleared.length) {
          const label = fields.find((field) => field.name === name)?.label ?? name;
          inputNotice = `Cleared ${cleared.map((field) => field.label).join(", ")} when you chose ${label}.`;
        }
      }
    }
    drafts[name] = value;
    delete errors[name];
    checked = undefined;
    plan = undefined;
    message = "";
    job = "";
  }

  async function preflight(event: SubmitEvent) {
    event.preventDefault();
    if (!operation || busy) return;
    const validated = collectParams(operation.params, drafts);
    if (Object.hasOwn(operation.params.properties, "network")) validated.params.network = "off";
    if (Object.hasOwn(operation.params.properties, "download")) validated.params.download = false;
    errors = validated.errors;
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
      submitted((await lookupJob(pending)).id);
      pending = "";
      message = "";
    } catch (error) {
      canReplay = error instanceof ApiError && error.code === "unknown_job";
      message = canReplay
        ? "The server has not recorded this job. You can resend it with the original ID."
        : "Could not confirm the job. Check its status before trying another run.";
    } finally { phase = "idle"; }
  }

  async function replay() {
    if (!pending || !checked || !canReplay || phase !== "idle") return;
    phase = "starting";
    canReplay = false;
    try {
      submitted((await start(op, checked, pending)).id);
      pending = "";
      message = "";
    } catch {
      await recover();
    } finally { phase = "idle"; }
  }

  async function run() {
    if (!checked || busy || job) return;
    const id = newJobId();
    phase = "starting";
    message = "";
    try { submitted((await start(op, checked, id)).id); }
    catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
        message = error.message;
        checked = undefined;
        plan = undefined;
      } else {
        pending = id;
        await recover();
      }
    } finally { phase = "idle"; }
  }

  function submitted(id: string) {
    job = id;
    onSubmitted?.(id);
  }

</script>

{#snippet control(field: (typeof groups)[number]["fields"][number])}
  <FieldControl {field} {op} value={drafts[field.name]} error={errors[field.name]} disabled={busy}
    update={(value) => update(field.name, value)} />
{/snippet}

{#if loadError}
  <p role="alert">{loadError}</p><button type="button" class="tool-button" onclick={load}>Try again</button>
{:else if !operation}
  <p role="status">Loading tool options…</p>
{:else}
  <p class="summary">{explain?.summary ?? operation.summary}</p>
  {#if explain}
    <details class="tool-disclosure">
      <summary><ChevronRight size={16} aria-hidden="true" /> What is this for?</summary>
      <p>{explain.explanation}</p>
    </details>
  {/if}
  {#if operation.params.properties.download}
    <p class="offline">{referenceText.toolOffline} <a href="#references">{referenceText.manage}</a></p>
  {/if}
  {#if operation.destructive}<p class="warning">Some options can remove existing files. The server requires separate permission for those actions.</p>{/if}
  <form onsubmit={preflight} novalidate>
    {#if primary.length && (choices.length || person || file)}
      <div class="source">
        <label for="tool-library-source">Library file {#if selectedPerson}<strong>for {selectedPerson.name}</strong>{/if}</label>
        <select id="tool-library-source" class="tool-input" value={source?.file.id ?? ""} disabled={busy} onchange={(e) => chooseLibrary(e.currentTarget.value)}>
          <option value="">Choose a file or browse below</option>
          {#each choices as item (item.file.id)}
            <option value={item.file.id}>{item.name} · {item.file.name} ({item.file.tag})</option>
          {/each}
        </select>
        {#if !choices.length}<small>No compatible Library files are available for this operation. Browse below.</small>
        {:else if file && !choices.some((item) => item.file.id === file)}<small>The linked file is not available for this operation.</small>{/if}
      </div>
    {/if}
    {#if inputNotice}<p class="notice" role="status">{inputNotice}</p>{/if}
    {#if groups.some(({ fields }) => fields.some((field) => !field.advanced))}
      <div class="sheet settings">
        {#each groups as group (group.label)}
          {@const essentials = group.fields.filter((field) => !field.advanced)}
          {#if essentials.length}
            <fieldset disabled={busy}>
              <legend>{group.label}</legend>
              {#each essentials as field (field.name)}{@render control(field)}{/each}
            </fieldset>
          {/if}
        {/each}
      </div>
    {/if}
    {#if advanced.length}
      <details class="tool-disclosure" open={advanced.some((field) => errors[field.name]) || undefined}>
        <summary><ChevronRight size={16} aria-hidden="true" /> More options</summary>
        <div class="sheet settings">{#each advanced as field (field.name)}{@render control(field)}{/each}</div>
      </details>
    {/if}
    <div bind:this={preflightPanel} tabindex="-1">
      <Preflight {plan} {hardware} {operation} />
    </div>
    <div class="actionbar">
      <div>
        <strong>{job ? "Submission recorded" : plan?.ready ? `${duration(plan)} · ${bytes(plan.memory_bytes)} peak RAM · ${bytes(plan.output_bytes)} output` : "Run on this computer"}</strong>
        <span>{message || (plan?.ready ? "Estimates are not reservations." : plan ? "Review preflight before starting." : "Offline preflight required.")}</span>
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
          <button class="primary" type="button" disabled={!checked || busy} onclick={run}><Play size={16} aria-hidden="true" />{phase === "starting" ? "Starting…" : action}</button>
        {/if}
      </div>
    </div>
  </form>
  {#if job}<JobReceipt id={job} {op} />{/if}
{/if}

<style>
  .summary { margin: 0 0 10px; }
  .warning { color: var(--c-warn); }
  .offline, .source small { font-size: 13px; color: var(--c-text-3); }
  .source { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: center; gap: 6px 12px; margin: 14px 0; }
  .source small { grid-column: 1 / -1; }
  .settings { padding: 6px 16px; border-radius: var(--v2-r-lg); margin-top: 14px; }
  fieldset { margin: 9px 0 0; border: 0; padding: 0; min-width: 0; }
  fieldset + fieldset { border-top: 1px solid var(--c-border); }
  .settings :global(.field + .field) { border-top: 1px solid var(--c-border); }
  legend { color: var(--c-text-3); font-size: 12px; font-weight: 650; padding: 0 5px 0 0; }
  .actionbar { position: sticky; z-index: 1; bottom: 0; background: var(--c-surface); border: 1px solid var(--c-border); border-radius: var(--v2-r) var(--v2-r) 0 0; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 12px; padding: 10px 12px; margin-top: 18px; }
  .actionbar span { display: block; color: var(--c-text-3); font-size: 12px; }
  .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  @media (max-width: 850px) { .source { grid-template-columns: minmax(0, 1fr); } }
</style>
