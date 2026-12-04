<script lang="ts">
  import { onMount } from "svelte";
  import { ArrowRight, Play } from "@lucide/svelte";
  import FieldControl from "./FieldControl.svelte";
  import { localPath } from "../guided/operations.ts";
  import type { Library } from "../library.ts";
  import { text } from "../strings.ts";
  import { ApiError, describe, estimate, lookupJob, newJobId, start, system, type Capabilities, type Description, type Estimate } from "./api.ts";
  import { catalog } from "./catalog.ts";
  import { collectParams, fieldType, groupedFields, type Draft, type Params } from "./schema.ts";

  let { op, library, person, file }: { op: string; library?: Library; person: string | null; file: string | null } = $props();
  let operation = $state<Description>();
  let hardware = $state<Capabilities>();
  let plan = $state<Estimate>();
  let checked = $state<Params>();
  let drafts = $state<Record<string, Draft>>({});
  let errors = $state<Record<string, string>>({});
  let message = $state("");
  let loadError = $state("");
  let phase = $state<"idle" | "checking" | "starting" | "recovering">("idle");
  let pending = $state("");
  let canReplay = $state(false);
  let job = $state("");
  let initialized = false;
  const controller = new AbortController();
  const localControls = new Set(["network", "allow_large_download", "download"]);
  const groups = $derived(operation ? groupedFields(operation.params)
    .map((group) => ({ ...group, fields: group.fields.filter((field) => !localControls.has(field.name)) }))
    .filter((group) => group.fields.length) : []);
  const busy = $derived(phase !== "idle" || Boolean(pending));
  const jobLink = $derived(`#jobs/${encodeURIComponent(job)}`);
  const alignments = ["BAM", "CRAM"];
  const sources: Readonly<Record<string, { name: string; formats: readonly string[]; list?: true }>> = {
    align: { name: "r1", formats: ["FASTQ"] },
    "info/coverage-sample": { name: "input", formats: alignments },
    "lineage/y-str": { name: "input", formats: alignments },
    "qc/relate": { name: "inputs", formats: [...alignments, "VCF", "GVCF", "BCF"], list: true },
  };
  const primary = $derived.by(() => {
    const source = sources[op];
    const property = source && operation?.params.properties[source.name];
    if (!property) return;
    if (source.list
      ? fieldType(property) === "array" && property.items?.format === "path"
      : fieldType(property) === "string" && property.format === "path") return source;
  });
  const sourceField = $derived(primary?.name);
  const choices = $derived((person && primary
    ? library?.people.find(({ id }) => id === person)?.files ?? [] : []).flatMap((candidate) => {
    const path = candidate.location ?? candidate.path;
    const fits = primary?.formats.includes(candidate.tag.toUpperCase());
    return fits && candidate.status !== "being_made" && path && localPath(path) && !(primary?.list && /[\r\n]/.test(path))
      ? [{ id: candidate.id, name: candidate.name, path }] : [];
  }));
  const source = $derived(choices.find((choice) => sourceField && choice.path === drafts[sourceField]));

  $effect(() => {
    if (initialized || !library || !operation || !sourceField) return;
    initialized = true;
    const entry = file ? choices.find(({ id }) => id === file) : choices.length === 1 ? choices[0] : undefined;
    if (entry && !Object.hasOwn(drafts, sourceField)) drafts[sourceField] = entry.path;
  });

  async function load() {
    loadError = "";
    try { operation = await describe(op, controller.signal); }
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

  function update(name: string, value: Draft) {
    drafts[name] = value;
    delete errors[name];
    checked = undefined;
    plan = undefined;
    message = "";
    job = "";
  }

  function chooseLibrary(id: string) {
    if (!primary) return;
    const path = choices.find((entry) => entry.id === id)?.path;
    if (!primary.list) {
      update(primary.name, path ?? "");
    } else if (path) {
      const current = drafts[primary.name];
      const lines = typeof current === "string" && current ? current.split(/\r?\n/) : [];
      if (!lines.includes(path)) update(primary.name, [...lines, path].join("\n"));
    }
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
      return;
    }
    phase = "checking";
    try {
      plan = await estimate(op, validated.params, controller.signal);
      if (plan.ready) checked = validated.params;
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
      job = (await lookupJob(pending)).id;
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
      job = (await start(op, checked, pending)).id;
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
    try { job = (await start(op, checked, id)).id; }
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

  function repairLink(repair: string) {
    const target = catalog.find(({ ops }) => ops.includes(repair));
    return target ? `#tools/${target.slug}?op=${encodeURIComponent(repair)}` : null;
  }

  function bytes(value: number | null) {
    if (value === null) return "Unknown";
    if (!value) return "None";
    const gib = 1024 ** 3;
    const mib = 1024 ** 2;
    const unit = value >= gib ? [gib, "GiB"] as const : value >= mib ? [mib, "MiB"] as const : [1, "B"] as const;
    return `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(value / unit[0])} ${unit[1]}`;
  }
</script>

{#snippet control(field: (typeof groups)[number]["fields"][number])}
  <FieldControl {field} value={drafts[field.name]} error={errors[field.name]} disabled={busy}
    update={(value) => update(field.name, value)} />
{/snippet}

{#if loadError}
  <p role="alert">{loadError}</p><button type="button" onclick={load}>Try again</button>
{:else if !operation}
  <p role="status">Loading tool options…</p>
{:else}
  <p class="summary">{operation.summary}</p>
  {#if operation.params.properties.download}
    <p>This tool runs offline here. Download missing public resources in Classic before running it.</p>
  {/if}
  {#if operation.destructive}<p class="warning">Some options can remove existing files. The server requires separate permission for those actions.</p>{/if}
  <form onsubmit={preflight}>
    {#if sourceField && choices.length > 1}
      <label class="operation">{text.librarySource}
        <select value={source?.id ?? ""} disabled={busy} onchange={(event) => chooseLibrary(event.currentTarget.value)}>
          <option value="">{text.chooseSource}</option>
          {#each choices as choice (choice.id)}<option value={choice.id}>{choice.name}</option>{/each}
        </select>
      </label>
    {/if}
    {#each groups as group (group.label)}
      <fieldset disabled={busy}>
        <legend>{group.label}</legend>
        <div class="fields">
          {#each group.fields.filter((field) => !field.advanced) as field (field.name)}
            {@render control(field)}
          {/each}
        </div>
        {#if group.fields.some((field) => field.advanced)}
          <details open={group.fields.some((field) => field.advanced && errors[field.name]) || undefined}>
            <summary>Advanced options</summary>
            <div class="fields">
              {#each group.fields.filter((field) => field.advanced) as field (field.name)}
                {@render control(field)}
              {/each}
            </div>
          </details>
        {/if}
      </fieldset>
    {/each}
    <section class="plan" aria-label="Before you run">
      <h3>Before you run</h3>
      {#if hardware}
        <p>{hardware.architecture ?? "Unknown architecture"} · {hardware.logical_cpus ?? "Unknown"} logical CPUs · {bytes(hardware.memory_bytes)} RAM · GPU: {hardware.gpu ?? "unknown"}</p>
      {/if}
      {#if plan}
        <p role="status">{plan.ready ? "Preflight checks passed. The job still validates its inputs when it runs." : "Needs attention before this job can run."}</p>
        {#if plan.diagnostics.length}
          <ul>
            {#each plan.diagnostics as diagnostic, index (index)}
              {@const link = diagnostic.repair_op && repairLink(diagnostic.repair_op)}
              <li>{diagnostic.message}{#if link} <a href={link}>Open repair tool</a>{/if}</li>
            {/each}
          </ul>
        {/if}
        {#if plan.steps.length}<ol>{#each plan.steps as step, index (index)}<li>{step}</li>{/each}</ol>{/if}
        <dl>
          <div><dt>Output space</dt><dd>{bytes(plan.output_bytes)}</dd></div>
          <div><dt>Temporary space</dt><dd>{bytes(plan.temp_bytes)}</dd></div>
          <div><dt>Memory</dt><dd>{bytes(plan.memory_bytes)}</dd></div>
          <div><dt>Download</dt><dd>{bytes(plan.download_bytes)}</dd></div>
        </dl>
        {#if plan.uncertainty.length}
          <ul>{#each plan.uncertainty as note, index (index)}<li>{note}</li>{/each}</ul>
        {/if}
      {:else}
        <p>Check inputs and estimated resources without starting a job.</p>
      {/if}
      {#if message}<p role="alert">{message}</p>{/if}
      <div class="actions">
        <button type="submit" disabled={busy}>{phase === "checking" ? "Checking…" : plan ? "Check again" : "Check inputs"}</button>
        {#if job}
          <a class="primary" href={jobLink}>View job <ArrowRight size={16} aria-hidden="true" /></a>
        {:else if pending}
          <button type="button" disabled={phase !== "idle"} onclick={recover}>Find submitted job</button>
          {#if canReplay}<button type="button" onclick={replay}>Resend with the same job ID</button>{/if}
        {:else}
          <button class="primary" type="button" disabled={!checked || busy} onclick={run}><Play size={16} aria-hidden="true" />{phase === "starting" ? "Starting…" : "Start"}</button>
        {/if}
      </div>
    </section>
  </form>
{/if}

<style>
  .summary { margin: 0 0 14px; }
  .warning { color: var(--c-warn); }
  fieldset { margin: 0 0 15px; border: 1px solid var(--c-border); border-radius: var(--v2-r); padding: 12px 14px 14px; min-width: 0; }
  legend { color: var(--c-text-3); font-size: 12px; font-weight: 650; letter-spacing: .04em; padding-inline: 5px; text-transform: uppercase; }
  .fields { display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); }
  details > summary { cursor: pointer; margin-top: 8px; color: var(--c-primary); }
  details > .fields { margin-top: 12px; }
  .plan { border-top: 1px solid var(--c-border); padding-top: 12px; }
  h3 { margin: 0; }
  .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  button:not(.primary) { background: var(--c-surface); color: var(--c-text); border: 1px solid var(--c-border-strong); min-height: var(--v2-h); border-radius: var(--v2-r); padding-inline: 10px; }
  dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 8px; }
  dd { margin: 3px 0 0; font-variant-numeric: tabular-nums; }
  dt { color: var(--c-text-3); }
</style>
