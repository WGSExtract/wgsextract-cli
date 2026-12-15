<script lang="ts">
  import { onDestroy, untrack } from "svelte";
  import { active } from "../../jobs/api.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { message } from "../../locale.ts";
  import type { Person } from "../../library.ts";
  import { sampleSex, sexSource } from "../../sample-sex.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { ApiError, lookupJob, newJobId, start } from "../../tools/api.ts";
  import {
    activeSexDetectJob,
    bestSexDetectionSource,
    hasAttemptedAutoSexDetect,
    markAutoSexDetectAttempted,
    needsAutoSexDetection,
    SAMPLE_DETECT_SEX_OP,
    sexDetectAttemptKey,
    sexDetectParams,
  } from "./person-sex-detect.ts";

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
      op: "sample/set",
    })
  );
  const candidate = $derived(canDetect ? bestSexDetectionSource(person) : undefined);
  const runningStoreJob = $derived(
    candidate?.path && jobs ? activeSexDetectJob(jobs.jobs.values(), candidate.path) : undefined
  );

  let activeRun = $state<{ personId: string; jobId: string; manual: boolean } | null>(null);
  let statusMessage = $state("");
  let errorMessage = $state("");
  let mounted = true;

  const busy = $derived(Boolean((activeRun && activeRun.personId === person.id) || runningStoreJob));

  onDestroy(() => {
    mounted = false;
  });

  $effect(() => {
    void person.id;
    statusMessage = "";
    errorMessage = "";
  });

  function finishRun(
    run: { personId: string; jobId: string; manual: boolean },
    status: string,
    sexValue?: unknown,
    failureMessage?: string
  ) {
    if (activeRun?.jobId === run.jobId) activeRun = null;
    if (status === "succeeded") {
      refreshLibrary?.();
      if (mounted && run.manual && person.id === run.personId && sexValue === "Unknown") {
        statusMessage = message("next.ui.routes.personSex.determine-inconclusive");
      }
      return;
    }
    if (mounted && run.manual && person.id === run.personId) {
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
      finishRun(run, job.status, job.result?.metrics?.sex, job.error?.message);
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

    const jobId = newJobId();
    const run = { personId, jobId, manual };
    activeRun = run;

    try {
      const receipt = await start(SAMPLE_DETECT_SEX_OP, sexDetectParams(file), jobId, AbortSignal.timeout(30_000), {
        surface: "person",
        people: [personName],
      });
      const id = receipt?.id || jobId;
      const submittedRun = { personId, jobId: id, manual };
      if (mounted) activeRun = submittedRun;
      onSubmitted?.(id);
      if (jobs) {
        await jobs.refresh();
        const settled = jobs.jobs.get(id);
        if (settled && !active(settled)) {
          finishRun(submittedRun, settled.status, settled.result?.metrics?.sex, settled.error?.message);
        }
      } else {
        const detail = await lookupJob(id, AbortSignal.timeout(15_000));
        finishRun(submittedRun, detail.status, detail.result?.metrics?.sex, detail.error?.message);
      }
    } catch (reason) {
      if (activeRun?.jobId === run.jobId) activeRun = null;
      if (mounted && manual && person.id === personId) {
        errorMessage =
          reason instanceof ApiError && reason.message
            ? reason.message
            : message("next.ui.routes.personSex.determine-failed");
      }
    }
  }

  $effect(() => {
    if (!canDetect || !candidate || !needsAutoSexDetection(person)) return;
    if (busy) return;
    const key = sexDetectAttemptKey(person.id, candidate);
    if (hasAttemptedAutoSexDetect(key)) return;
    untrack(() => {
      void runDetect(false);
    });
  });
</script>

<p class="person-sex-line">
  <strong>{message("next.ui.routes.personSex.sample-sex")}</strong>
  {fact?.value ?? "Unknown"} ({sexSource(fact)}).
  {#if busy}
    <span class="person-sex-status" role="status">
      {message("next.ui.routes.personSex.determining-sample-sex")}
    </span>
  {/if}
  {#if candidate}
    <button type="button" class="ui-button" data-size="small" disabled={busy} onclick={() => void runDetect(true)}>
      {message("next.ui.routes.personSex.determine-sample-sex")}
    </button>
  {/if}
  {#if editable && choices.length}<a class="ui-button" data-size="small" href={correctionHref}>
      {message("next.ui.routes.personSex.correct-sample-sex")}
    </a>{/if}
</p>
{#if statusMessage}
  <p class="person-sex-note" role="status">{statusMessage}</p>
{/if}
{#if errorMessage}
  <p class="person-sex-error" role="alert">{errorMessage}</p>
{/if}
{#if reported.length}
  <details>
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

<style>
  p,
  details {
    margin: 4px 0 0;
    font-size: var(--fs-sm, 13px);
  }
  .person-sex-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .person-sex-status,
  .person-sex-note {
    color: var(--muted, #5c6370);
  }
  .person-sex-error {
    color: var(--danger, #b42318);
  }
  ul {
    padding-inline-start: 1.35em;
  }
  li {
    overflow-wrap: anywhere;
  }
  @media (max-width: 600px) {
    .person-sex-line > a,
    .person-sex-line > button {
      display: flex;
      inline-size: fit-content;
      margin-block-start: var(--sp-1);
    }
  }
</style>
