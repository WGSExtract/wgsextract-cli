<script lang="ts">
  import { onMount } from "svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import BatchOutcomes from "../batch/BatchOutcomes.svelte";
  import type { BatchPlan } from "../batch/plan.ts";
  import type { BatchOutcome, createBatchRun } from "../batch/run.svelte.ts";
  import { batchText } from "../batch/strings.ts";
  import { localPath } from "../guided/operations.ts";
  import type { Library } from "../library.ts";
  import { message } from "../locale.ts";
  import { dependencyTarget, onDependencyRecheck } from "../settings/dependency-route.ts";
  import { estimateCaller, type Operation } from "../tools/api.ts";
  import { compatibleFile, libraryChoices, sourcePath } from "../tools/context.ts";
  import PathPicker from "../tools/PathPicker.svelte";
  import {
    callers,
    callerPlan,
    candidatesFor,
    cellLabel,
    columns,
    variantType,
    variantTypeTooltip,
    type CallerCheck,
  } from "./matrix.ts";

  let {
    route,
    available,
    library,
    person,
    file,
    batch,
    confirm,
  }: {
    route: string;
    available: ReadonlyMap<string, Operation>;
    library?: Library;
    person: string | null;
    file: string | null;
    batch: ReturnType<typeof createBatchRun>;
    confirm: (plan: BatchPlan, opener: HTMLElement) => void;
  } = $props();

  const keys = {
    alignment: "next.callers.alignment",
    blocked: "next.callers.blocked",
    caller: "next.callers.caller",
    check: "next.callers.check",
    checkFailed: "next.callers.checkFailed",
    checked: "next.callers.checked",
    checking: "next.callers.checking",
    chooseLibrary: "next.callers.chooseLibrary",
    folder: "next.callers.folder",
    gpu: "next.callers.gpu",
    intro: "next.callers.intro",
    library: "next.callers.library",
    missing: "next.callers.missing",
    mode: "next.callers.mode",
    notOffered: "next.callers.notOffered",
    ready: "next.callers.ready",
    reference: "next.callers.reference",
    retry: "next.callers.retry",
    review: "next.callers.review",
    selectAll: "next.callers.selectAll",
    selectNone: "next.callers.selectNone",
    selectionBlocked: "next.callers.selectionBlocked",
    unchecked: "next.callers.unchecked",
  };
  const label = (key: keyof typeof keys) => message(keys[key]);
  const paths = $derived(
    libraryChoices(library, person).flatMap(({ file, name }) => {
      const path = sourcePath(file);
      return path && compatibleFile(file, "call/all", "input")
        ? [{ id: file.id, path, label: `${name} · ${file.name}` }]
        : [];
    })
  );
  let input = $state<string>();
  const alignment = $derived(input ?? paths.find(({ id }) => id === file)?.path ?? "");
  let ref = $state("");
  let folder = $state("");
  let checking = $state(false);
  let controller: AbortController | undefined;
  let checkedContext: string | undefined;
  const checks = new SvelteMap<string, CallerCheck>();
  const selection = new SvelteSet<string>();
  const gpu = new SvelteSet<string>();
  const offered = $derived(callers.flatMap(({ cells }) => cells.filter(({ op }) => available.has(op))));
  const selected = $derived(offered.filter(({ id }) => selection.has(id)));
  const checkContext = $derived(JSON.stringify([alignment, ref, folder, [...gpu], offered.map(({ id }) => id)]));
  const canCheck = $derived(
    !checking &&
      offered.length > 0 &&
      localPath(alignment) &&
      (!folder.trim() || localPath(folder)) &&
      (!ref.trim() || localPath(ref))
  );
  const checked = $derived(selected.flatMap(({ id }) => checks.get(id) ?? []));
  const canReview = $derived(
    !batch.busy &&
      !checking &&
      selected.length > 0 &&
      checked.length === selected.length &&
      checked.every(({ ready }) => ready)
  );

  onMount(() => {
    const scope = new AbortController();
    onDependencyRecheck(scope.signal, () => {
      if (canCheck) void check();
    });
    return () => {
      scope.abort();
      controller?.abort();
    };
  });

  $effect(() => {
    if (checkContext !== checkedContext) {
      controller?.abort();
      checking = false;
      checks.clear();
    }
  });

  async function check() {
    if (!canCheck) return;
    const active = new AbortController();
    checkedContext = checkContext;
    controller = active;
    checking = true;
    checks.clear();
    const candidates = candidatesFor(available, alignment.trim(), ref.trim(), folder.trim(), gpu);
    let cursor = 0;
    async function next() {
      while (!active.signal.aborted && cursor < candidates.length) {
        const candidate = candidates[cursor++];
        if (!candidate) continue;
        try {
          const signal = AbortSignal.any([active.signal, AbortSignal.timeout(30_000)]);
          const { ready, diagnostics } = await estimateCaller(candidate.cell.op, candidate.params, signal, {
            id: candidate.id,
            origin: { surface: "batch" },
          });
          if (!active.signal.aborted) checks.set(candidate.cell.id, { candidate, ready, diagnostics });
        } catch (error) {
          if (!active.signal.aborted)
            checks.set(candidate.cell.id, {
              candidate,
              ready: false,
              diagnostics: [
                {
                  code: "caller_check_failed",
                  severity: "error",
                  message: error instanceof Error ? error.message : label("checkFailed"),
                },
              ],
            });
        }
      }
    }
    await Promise.all([next(), next()]);
    if (!active.signal.aborted) checking = false;
  }

  function review(opener: HTMLElement) {
    if (!canReview) return;
    const name = alignment.trim().split(/[/\\]/).at(-1) || alignment;
    confirm(callerPlan(name, checked), opener);
  }
</script>

<section class="caller-matrix" aria-labelledby="caller-matrix-title">
  <header>
    <h3 id="caller-matrix-title">{label("mode")}</h3>
    <p>{label("intro")}</p>
  </header>

  <div class="sheet sheet-pad inputs">
    {#if paths.length}
      <label>
        {label("library")}
        <select
          value={paths.some(({ path }) => path === alignment) ? alignment : ""}
          onchange={(event) => (input = event.currentTarget.value)}
        >
          <option value="">{label("chooseLibrary")}</option>
          {#each paths as choice (choice.id)}
            <option value={choice.path}>{choice.label}</option>
          {/each}
        </select>
      </label>
    {/if}
    <div class="path-field">
      <label>
        {label("alignment")}
        <input type="text" value={alignment} oninput={(event) => (input = event.currentTarget.value)} />
      </label>
      <PathPicker
        label={label("alignment")}
        mode="file"
        disabled={false}
        formats={["BAM", "CRAM"]}
        choose={(path: string) => (input = path)}
      />
    </div>
    <div class="path-field">
      <label>
        {label("reference")}
        <input type="text" bind:value={ref} />
      </label>
      <PathPicker
        label={label("reference")}
        mode="file-or-folder"
        disabled={false}
        reference
        formats={[]}
        choose={(path: string) => (ref = path)}
      />
    </div>
    <div class="path-field">
      <label>
        {label("folder")}
        <input type="text" bind:value={folder} />
      </label>
      <PathPicker
        label={label("folder")}
        mode="folder"
        disabled={false}
        formats={[]}
        choose={(path: string) => (folder = path)}
      />
    </div>
  </div>
  <div class="sheet matrix-panel">
    <div class="matrix-actions selection-actions">
      <button
        type="button"
        class="ui-button"
        disabled={!offered.length}
        onclick={() => offered.forEach(({ id }) => selection.add(id))}
      >
        {label("selectAll")}
      </button>
      <button type="button" class="ui-button" disabled={!selected.length} onclick={() => selection.clear()}>
        {label("selectNone")}
      </button>
      <span>{message("next.callers.selected", { count: selected.length })}</span>
    </div>

    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the caller matrix.) -->
    <div class="table-scroll matrix-table" role="region" aria-label={label("caller")} tabindex="0">
      <table class="data-table" aria-labelledby="caller-matrix-title">
        <thead>
          <tr>
            <th scope="col">{label("caller")}</th>
            {#each columns as column (column)}<th scope="col" title={variantTypeTooltip(column)}>
                {variantType(column)}
              </th>{/each}
            <th scope="col">{label("gpu")}</th>
          </tr>
        </thead>
        <tbody>
          {#each callers as caller (caller.name)}
            {@const offeredCells = caller.cells.filter(({ op }) => available.has(op))}
            {@const rows = offeredCells.flatMap(({ id }) => checks.get(id) ?? [])}
            {@const accelerated = caller.gpu && offeredCells[0]}
            {@const callerLabel = `matrix-${caller.cells[0]?.id ?? caller.name}`}
            <tr>
              <th id={callerLabel} scope="row">{caller.name}</th>
              {#each columns as column (column)}
                {@const cell = offeredCells.find(({ type }) => type === column)}
                <td>
                  {#if cell}
                    <input
                      type="checkbox"
                      aria-label={cellLabel(caller, cell)}
                      checked={selection.has(cell.id)}
                      onchange={(event) =>
                        event.currentTarget.checked ? selection.add(cell.id) : selection.delete(cell.id)}
                    />
                  {:else}
                    <span aria-hidden="true">—</span>
                  {/if}
                </td>
              {/each}
              <td>
                {#if accelerated}
                  <input
                    type="checkbox"
                    aria-label={message("next.callers.gpuFor", { caller: caller.name })}
                    checked={gpu.has(accelerated.id)}
                    onchange={(event) =>
                      event.currentTarget.checked ? gpu.add(accelerated.id) : gpu.delete(accelerated.id)}
                  />
                {:else}<span aria-hidden="true">—</span>{/if}
              </td>
            </tr>
            <tr class="readiness">
              <td headers={callerLabel} colspan={columns.length + 2}>
                {#if !offeredCells.length}
                  {label("notOffered")}
                {:else if rows.length}
                  <ul>
                    {#each rows as { candidate, diagnostics, ready } (candidate.cell.id)}
                      {@const missing = diagnostics.some(({ code }) => code === "tool_missing")}
                      <li>
                        {#if offeredCells.length > 1}<strong>{variantType(candidate.cell.type)}:</strong>{/if}
                        {ready ? label("ready") : missing ? label("missing") : label("blocked")}
                        {#each diagnostics as diagnostic, index (index)}
                          {@const target = dependencyTarget(diagnostic, route)}
                          <div>
                            {diagnostic.message}{#if target}
                              <a href={target.href}>{target.label}</a>{/if}
                          </div>
                        {/each}
                      </li>
                    {/each}
                  </ul>
                {:else}
                  {checking ? label("checking") : label("unchecked")}
                {/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
    <div class="matrix-footer">
      <span role="status">
        {#if checking}{label("checking")}
        {:else if selected.some(({ id }) => checks.get(id)?.ready === false)}{label("selectionBlocked")}
        {:else if checks.size}{label("checked")}
        {/if}
      </span>
      <div class="matrix-actions">
        <button type="button" class="ui-button" onclick={check} disabled={!canCheck}>
          {checking ? label("checking") : label("check")}
        </button>
        <button
          type="button"
          class="ui-button"
          data-kind="primary"
          disabled={!canReview}
          onclick={(event) => review(event.currentTarget)}
        >
          {label("review")}
        </button>
      </div>
    </div>
  </div>
</section>

{#if batch.progress}
  <div class="matrix-actions">
    <span role="status">{batch.progress.label}</span>
    <button type="button" class="ui-button" disabled={batch.stopping && !batch.cancelError} onclick={batch.cancel}>
      {batchText.cancelRemaining}
    </button>
  </div>
{/if}
{#if batch.cancelError}<p role="alert">{batch.cancelError}</p>{/if}
{#if batch.outcomes.length}
  <BatchOutcomes
    outcomes={batch.outcomes}
    succeeded={batch.succeeded}
    people={library?.people ?? []}
    unassigned={library?.unassigned ?? []}
  >
    {#snippet action(outcome: BatchOutcome)}
      {#if batch.canRetry(outcome.item)}
        <button type="button" class="ui-button" onclick={() => batch.retry(outcome.item)}>{label("retry")}</button>
      {/if}
    {/snippet}
  </BatchOutcomes>
{/if}

<style>
  .caller-matrix {
    display: grid;
    gap: var(--sp-3);
    margin-block: var(--sp-3) var(--sp-4);
  }
  h3,
  p {
    margin: 0;
  }
  header p {
    margin-block-start: var(--sp-1);
  }
  .inputs,
  .inputs label {
    display: grid;
    gap: var(--sp-2);
  }
  .inputs {
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 18rem), 1fr));
    align-items: end;
  }
  .path-field {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: end;
    gap: var(--sp-2);
  }
  .inputs :is(input, select) {
    width: 100%;
    min-width: 0;
    min-height: 36px;
    padding: 5px 8px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    font: inherit;
  }
  .matrix-actions,
  .matrix-footer {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: var(--sp-2);
  }
  .selection-actions,
  .matrix-footer {
    padding: var(--sp-3) var(--sp-4);
  }
  .matrix-footer {
    position: sticky;
    inset-block-end: 0;
    z-index: 1;
    justify-content: space-between;
    border-block-start: 1px solid var(--c-border);
    border-end-start-radius: inherit;
    border-end-end-radius: inherit;
    background: var(--c-surface);
  }
  .matrix-footer .matrix-actions {
    margin-inline-start: auto;
  }
  .matrix-actions span,
  .matrix-footer > span,
  .readiness {
    color: var(--c-text-2);
  }
  .matrix-table {
    border-block-start: 1px solid var(--c-border);
  }
  table {
    min-inline-size: 29rem;
  }
  table :is(th, td) {
    text-align: center;
  }
  table th:first-child,
  .readiness td {
    text-align: start;
  }
  .readiness td {
    border-block-start: 0;
    padding-block: 0 var(--sp-3);
    padding-inline: var(--sp-3);
    overflow-wrap: anywhere;
  }
  ul {
    display: grid;
    gap: var(--sp-1);
    margin: 0;
    padding: 0;
    list-style: none;
  }
</style>
