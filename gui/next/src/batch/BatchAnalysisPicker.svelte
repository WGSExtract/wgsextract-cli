<script lang="ts">
  import { tick } from "svelte";
  import { message } from "../locale.ts";
  import type { Job } from "../jobs/api.ts";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import MultiSources from "../tools/MultiSources.svelte";
  import type { PickedSource, SourceRule } from "../tools/multi-sources.ts";
  import { analyses, analysisPeople } from "./analyses.ts";
  import type { BatchPlan } from "./plan.ts";
  import { reviewAnalyses } from "./review-analyses.ts";
  import { batchText as t } from "./strings.ts";

  let {
    people,
    jobs,
    busy,
    reserved,
    confirm,
    openRequest,
  }: {
    people: Person[];
    jobs: ReadonlyMap<string, Job>;
    busy: boolean;
    reserved: (id: string) => boolean;
    confirm: (plan: BatchPlan, opener: HTMLElement) => void;
    /** Set while the URL asks for the picker; a new value reopens it after a close. */
    openRequest?: number;
  } = $props();
  let open = $state(false);
  let op = $state("");
  let selected = $state.raw<PickedSource[]>([]);
  let rerun = $state(false);
  let controller = $state.raw<AbortController>();
  let error = $state("");
  let opener: HTMLButtonElement;
  let select = $state<HTMLSelectElement>();
  const analysis = $derived(analyses.find((recipe) => recipe.op === op));
  const choices = $derived(analysis ? analysisPeople(analysis, people) : []);
  const rows = $derived(
    choices.map(({ person, source, warning, reason, reasonIsAbsence }) => {
      const pending = source && reserved(`${op}:${person.id}:${source.file.id}`);
      return {
        person,
        files: source && !pending ? [source] : [],
        reason: pending ? t.pending : reason,
        reasonIsAbsence: !pending && reasonIsAbsence,
        warning,
      };
    })
  );
  const picked = $derived(
    choices.filter(
      ({ person, source }) =>
        source &&
        rows.find((row) => row.person.id === person.id)?.files.length &&
        selected.some(({ person: owner, file }) => owner?.id === person.id && file?.id === source.file.id)
    )
  );
  const rule: SourceRule = {
    field: "batch-analysis",
    title: t.people,
    accepts: "",
    formats: [],
    minimum: 1,
    oneFilePerPerson: true,
  };

  $effect(() => {
    if (openRequest !== undefined) open = true;
  });

  $effect(() => () => controller?.abort());

  async function toggle() {
    if (open) controller?.abort();
    open = !open;
    await tick();
    if (open) select?.focus();
    else opener.focus();
  }

  async function review(button: HTMLElement) {
    if (!analysis || !picked.length || controller || busy) return;
    const attempt = new AbortController();
    controller = attempt;
    error = "";
    try {
      const plan = await reviewAnalyses(
        analysis,
        picked,
        [...jobs.values()],
        rerun,
        AbortSignal.any([attempt.signal, AbortSignal.timeout(90_000)])
      );
      if (!attempt.signal.aborted) confirm(plan, button);
    } catch (reason) {
      if (!attempt.signal.aborted) error = reason instanceof Error ? reason.message : t.checkFailed;
    } finally {
      controller = undefined;
    }
  }
</script>

<section class="batch-analysis" aria-label={message("next.batch.title")}>
  <button type="button" class="ui-button" bind:this={opener} hidden={open} onclick={toggle}>
    {t.open}
  </button>
  {#if open}
    <div class="sheet sheet-pad batch-analysis-panel">
      <h2>{message("next.batch.title")}</h2>
      <div class="analysis">
        <label for="batch-operation"><strong>{t.analysis}</strong></label>
        <select
          id="batch-operation"
          class="tool-input"
          bind:this={select}
          value={op}
          disabled={!!controller || busy}
          onchange={(event) => {
            op = event.currentTarget.value;
            selected = [];
            error = "";
            rerun = false;
          }}
        >
          <option value="">{t.choose}</option>
          {#each analyses as recipe (recipe.op)}<option value={recipe.op}>{recipe.title}</option>{/each}
        </select>
      </div>
      {#if analysis}
        <p class="hint">{t.bestFile}</p>
        {#if analysis.localDataNote}<p class="hint">{analysis.localDataNote}</p>{/if}
        <MultiSources
          {rule}
          fixedPeople={rows}
          {selected}
          disabled={!!controller || busy}
          change={(next: PickedSource[]) => {
            selected = next;
            error = "";
          }}
        />
      {/if}
      {#if error}<p class="batch-error" role="alert">{error}</p>{/if}
      {#if busy}<p class="hint" role="status">{t.batchBusy}</p>{/if}
      <footer>
        {#if analysis}
          <label class="rerun">
            <input type="checkbox" bind:checked={rerun} disabled={!!controller || busy} />{t.runAgain}
          </label>
        {/if}
        {#if controller}<span role="status">{t.checking}</span>{/if}
        <button type="button" class="ui-button" onclick={() => (controller ? controller.abort() : void toggle())}>
          {controller ? t.cancelCheck : text.close}
        </button>
        <button
          type="button"
          class="ui-button"
          data-kind="primary"
          disabled={!picked.length || busy || !!controller}
          onclick={(event) => review(event.currentTarget)}
        >
          {t.review}
        </button>
      </footer>
    </div>
  {/if}
</section>

<style>
  .batch-analysis {
    margin-block: 0 var(--sp-4);
  }
  button[hidden] {
    display: none;
  }
  .batch-analysis-panel {
    display: grid;
    gap: var(--sp-3);
  }
  h2 {
    margin: 0;
  }
  .analysis {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--sp-2) var(--sp-4);
  }
  .analysis select {
    min-inline-size: min(16rem, 100%);
  }
  p {
    margin: 0;
  }
  footer,
  .rerun {
    display: flex;
    align-items: center;
    gap: var(--sp-2);
  }
  footer {
    flex-wrap: wrap;
    justify-content: flex-end;
    border-block-start: 1px solid var(--c-border);
    padding-block-start: var(--sp-3);
  }
  .rerun {
    margin-inline-end: auto;
  }
  .rerun input {
    margin-inline: 0;
    accent-color: var(--c-primary);
  }
  .batch-error {
    color: var(--c-danger);
  }
</style>
