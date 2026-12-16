<script lang="ts">
  import { onDestroy, untrack } from "svelte";
  import { SvelteSet } from "svelte/reactivity";
  import { active } from "../../jobs/api.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { message } from "../../locale.ts";
  import type { Person } from "../../library.ts";
  import { sampleSex, sexSource } from "../../sample-sex.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { ApiError, lookupJob, newJobId, start, type ToolJob } from "../../tools/api.ts";
  import {
    activeSexDetectJob,
    bestSexDetectionSource,
    hasAttemptedAutoSexDetect,
    markAutoSexDetectAttempted,
    needsAutoSexDetection,
    observedSexFromJobResult,
    SAMPLE_DETECT_SEX_OP,
    sexDetectAttemptKey,
    sexDetectParams,
  } from "./person-sex-detect.ts";

  interface ActiveRun {
    token: number;
    personId: string;
    jobId: string;
    manual: boolean;
  }

  let {
    person,
    editable,
    canDetect = false,
    jobs,
    refreshLibrary,
    onSubmitted,
  }: {
    person: Person;
    editable: boolean;
    canDetect?: boolean;
    jobs?: JobsStore;
    refreshLibrary?: () => void;
    onSubmitted?: (id: string) => void;
  } = $props();

  const fact = $derived(sampleSex(person));
  const reported = $derived(person.files.filter((file) => file.observed_sex));
  const choices = $derived(
    person.files.filter(
      (file) => file.path && file.status !== "being_made" && file.status !== "online_only" && file.tag !== "FASTQ"
    )
  );
  const correctionHref = $derived(
    toolTaskHref("sample-facts", {
      person,
      file: choices.length === 1 ? choices[0] : undefined,
      op: "library/facts/set",
    })
  );
  const candidate = $derived(canDetect ? bestSexDetectionSource(person) : undefined);
  const runningStoreJob = $derived(
    candidate?.path && jobs ? activeSexDetectJob(jobs.jobs.values(), candidate.path) : undefined
  );

  let runSeq = 0;
  let activeRun = $state<ActiveRun | null>(null);
  let statusMessage = $state("");
  let errorMessage = $state("");
  let mounted = true;
  const settledTokens = new SvelteSet<number>();

  const busy = $derived(Boolean((activeRun && activeRun.personId === person.id) || runningStoreJob));

  onDestroy(() => {
    mounted = false;
  });

  let lastPersonId = "";
  $effect(() => {
    const id = person.id;
    if (id === lastPersonId) return;
    lastPersonId = id;
    statusMessage = "";
    errorMessage = "";
  });

  async function inspectManualOutcome(run: ActiveRun, inlineResult?: ToolJob["result"]) {
    let result = inlineResult;
    if (!result) {
      try {
        const detail = await lookupJob(run.jobId, AbortSignal.timeout(15_000));
        result = detail.result;
      } catch {
        return;
      }
    }
    const observed = observedSexFromJobResult(result);
    if (mounted && person.id === run.personId && run.token === runSeq && observed === "Unknown") {
      statusMessage = message("next.ui.routes.personSex.determine-inconclusive");
    }
  }

  function finishRun(run: ActiveRun, status: string, inlineResult?: ToolJob["result"], failureMessage?: string) {
    if (settledTokens.has(run.token)) return;
    settledTokens.add(run.token);
    if (activeRun?.token === run.token) activeRun = null;
    if (status === "succeeded") {
      refreshLibrary?.();
      if (run.manual) {
        void inspectManualOutcome(run, inlineResult);
      }
      return;
    }
    if (mounted && run.manual && person.id === run.personId && run.token === runSeq) {
      errorMessage = failureMessage || message("next.ui.routes.personSex.determine-failed");
    }
  }

  $effect(() => {
    const run = activeRun;
    if (!run || !jobs) return;
    void jobs.updated;
    const job = jobs.jobs.get(run.jobId);
    if (!job || active(job)) return;
    untrack(() => {
      finishRun(run, job.status, job.result, job.error?.message);
    });
  });

  async function runDetect(manual: boolean) {
    const file = candidate;
    const personId = person.id;
    const personName = person.name;
    if (!canDetect || !file?.path) return;
    if (busy) return;

    markAutoSexDetectAttempted(sexDetectAttemptKey(personId, file));
    statusMessage = "";
    errorMessage = "";

    const token = ++runSeq;
    const jobId = newJobId();
    const run: ActiveRun = { token, personId, jobId, manual };
    activeRun = run;

    try {
      const receipt = await start(SAMPLE_DETECT_SEX_OP, sexDetectParams(file), jobId, AbortSignal.timeout(30_000), {
        surface: "person",
        people: [personName],
      });
      const id = receipt?.id || jobId;
      const submittedRun: ActiveRun = { token, personId, jobId: id, manual };
      if (mounted && person.id === personId && activeRun?.token === token) {
        activeRun = submittedRun;
      }
      onSubmitted?.(id);
      if (jobs) {
        await jobs.refresh();
        const settled = jobs.jobs.get(id);
        if (settled && !active(settled)) {
          finishRun(submittedRun, settled.status, settled.result, settled.error?.message);
        }
      } else {
        const detail = await lookupJob(id, AbortSignal.timeout(15_000));
        finishRun(submittedRun, detail.status, detail.result, detail.error?.message);
      }
    } catch (reason) {
      if (activeRun?.token === token) activeRun = null;
      if (mounted && manual && person.id === personId && token === runSeq) {
        errorMessage =
          reason instanceof ApiError && reason.message
            ? reason.message
            : message("next.ui.routes.personSex.determine-failed");
      }
    }
  }

  $effect(() => {
    if (!canDetect || !candidate || !needsAutoSexDetection(person)) return;
    if (!jobs || jobs.loading || jobs.disconnected || jobs.updated === undefined) return;
    if (busy) return;
    const key = sexDetectAttemptKey(person.id, candidate);
    if (hasAttemptedAutoSexDetect(key)) return;
    untrack(() => {
      void runDetect(false);
    });
  });
</script>

<div class="person-sex">
  <div class="person-sex-row">
    <p class="person-sex-fact">
      <strong>{message("next.ui.routes.personSex.sample-sex")}</strong>
      <span class="person-sex-value">{fact?.value ?? "Unknown"}</span>
      <span class="person-sex-source">({sexSource(fact)}).</span>
      {#if busy}
        <span class="person-sex-status" role="status">
          {message("next.ui.routes.personSex.determining-sample-sex")}
        </span>
      {/if}
    </p>
    {#if candidate || (editable && choices.length)}
      <div class="person-sex-actions">
        {#if candidate}
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={busy}
            onclick={() => void runDetect(true)}
          >
            {message("next.ui.routes.personSex.determine-sample-sex")}
          </button>
        {/if}
        {#if editable && choices.length}
          <a class="ui-button" data-size="small" href={correctionHref}>
            {message("next.ui.routes.personSex.correct-sample-sex")}
          </a>
        {/if}
      </div>
    {/if}
  </div>
  {#if statusMessage}
    <p class="person-sex-note" role="status">{statusMessage}</p>
  {/if}
  {#if errorMessage}
    <p class="person-sex-error" role="alert">{errorMessage}</p>
  {/if}
  {#if reported.length}
    <details class="person-sex-details">
      <summary>{message("next.ui.routes.personSex.sex-evidence-by-file")}</summary>
      <ul>
        {#each reported as file (file.id)}
          <li>
            <bdi>{file.name}</bdi>: {file.observed_sex?.value} ({sexSource(file.observed_sex)}
            {#if file.observed_sex && file.observed_sex.value !== "Unknown"}; {`${file.observed_sex.confidence} ${message(
                "next.ui.routes.personSex.confidence"
              )}`}{/if}).
            {#if file.sex_evidence?.declared}
              {message("next.ui.routes.personSex.declared")} {file.sex_evidence.value}.{/if}
          </li>
        {/each}
      </ul>
    </details>
  {/if}
</div>

<style>
  .person-sex {
    margin-block-start: var(--sp-2, 8px);
    font-size: var(--fs-sm, 13px);
  }
  .person-sex-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 10px;
  }
  .person-sex-fact {
    margin: 0;
    line-height: 1.45;
    max-width: none;
    text-wrap: pretty;
  }
  .person-sex-source {
    color: var(--c-text-2, var(--muted, #5c6370));
  }
  .person-sex-actions {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    flex: 0 1 auto;
    max-inline-size: 100%;
  }
  .person-sex-actions > :global(.ui-button) {
    white-space: nowrap;
  }
  .person-sex-status,
  .person-sex-note {
    color: var(--c-text-2, var(--muted, #5c6370));
  }
  .person-sex-note,
  .person-sex-error {
    margin: 4px 0 0;
  }
  .person-sex-error {
    color: var(--c-danger, var(--danger, #b42318));
  }
  .person-sex-details {
    margin: 6px 0 0;
  }
  .person-sex-details > summary {
    cursor: pointer;
    color: var(--c-text-2, var(--muted, #5c6370));
    inline-size: fit-content;
  }
  ul {
    margin: 4px 0 0;
    padding-inline-start: 1.35em;
  }
  li {
    overflow-wrap: anywhere;
  }
  @media (max-width: 420px) {
    .person-sex-actions > :global(.ui-button) {
      white-space: normal;
      text-align: center;
    }
  }
</style>
