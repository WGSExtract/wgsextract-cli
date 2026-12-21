<script lang="ts">
  import { untrack } from "svelte";
  import { findLibrarySourceByPath } from "../components/library-source-picker.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { watchJob, type GenomeFile, type Person } from "../library.ts";
  import { sharedJobsStore } from "../jobs/store.svelte.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { message } from "../locale.ts";
  import { navigate } from "../router.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import type { TaskHeading } from "../tasks/guided-state.ts";
  import { taskHref } from "../tasks/routes.ts";
  import { newJobId } from "../tools/api.ts";
  import { choiceLabel } from "../tools/choice-labels.ts";
  import { sourcePath } from "../tools/context.ts";
  import type { InputSchema } from "../tools/schema.ts";
  import { inferFileBuild, matchBuildChoice } from "../tools/source-properties.ts";
  import AllOptions from "./AllOptions.svelte";
  import { readJob } from "./convert-jobs.ts";
  import { isCfasta } from "./dna-test.ts";
  import HirisPlexCoverage from "./HirisPlexCoverage.svelte";
  import HirisPlexDisclosure from "./HirisPlexDisclosure.svelte";
  import {
    acceptsHirisPlex,
    hirisplexAlignment,
    hirisplexBuilds,
    hirisplexOp,
    hirisplexRequest,
    hirisplexTask,
    hirisplexVcf,
    type HirisPlexAttempt,
    type HirisPlexSubmission,
  } from "./hirisplex-s.ts";
  import { jobLink, localPath, operationSchema, RequestError, startOperation } from "./operations.ts";
  import Preflight from "./Preflight.svelte";
  import { usePreflight } from "./preflight.svelte.ts";
  import { outputName, resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import SourceField from "./SourceField.svelte";
  import "./guided.css";

  const jobsStore = sharedJobsStore();

  let {
    header,
    person,
    fileId,
    installed,
    historyRevision,
    submissions,
  }: {
    header: TaskHeading;
    person?: Person;
    fileId?: string;
    installed: boolean;
    historyRevision: string;
    submissions: Map<string, HirisPlexSubmission>;
  } = $props();
  const id = $props.id();
  const files = $derived(
    person?.files.flatMap((file) => {
      const path = sourcePath(file);
      return path && file.status === "ready" && !file.compressed_copy_id && localPath(path) && acceptsHirisPlex(path)
        ? [{ ...file, path }]
        : [];
    }) ?? []
  );
  const sourcePerson = $derived(person && { ...person, files });
  const usable = $derived(files.filter((file) => !fileIssue(file)));
  const assigned = $derived(
    fileId ? files.find((file) => file.id === fileId) : usable.length === 1 ? usable[0] : undefined
  );
  let manual = $state("");
  const source = $derived(person ? (assigned?.path ?? "") : manual);
  const input = $derived(source.trim());
  const valid = $derived(localPath(input) && acceptsHirisPlex(input));
  const alignment = $derived(hirisplexAlignment(input));
  const variants = $derived(hirisplexVcf(input));
  let outdir = $state("");
  let ref = $state("");
  let build = $state("");
  let buildManual = false;
  let buildAutoFilled = false;
  const catalog = useLibraryCatalog();
  let sample = $state("");
  let minDepth = $state("");
  let schema = $state.raw<InputSchema>();
  const fields = $derived(schema?.properties);
  const params = $derived(hirisplexRequest(schema, input, { outdir, ref, build, sample, minDepth }));
  const submissionKey = $derived(JSON.stringify([person?.id, input]));
  const submission = $derived(submissions.get(submissionKey));
  const locked = $derived(
    submission?.state === "pending" ||
      submission?.state === "uncertain" ||
      submission?.state === "checking" ||
      submission?.state === "retryable" ||
      (submission?.state === "submitted" && !submission.terminal)
  );
  const jobId = $derived(submission?.state === "submitted" ? submission.id : undefined);
  const checkedParams = $derived(submission?.state === "retryable" ? submission.params : locked ? undefined : params);
  let availability = $state<"checking" | "ready" | "missing" | "error">("checking");
  let check = $state(0);
  let retrying = $state(false);
  const checks = usePreflight(
    () => hirisplexOp,
    () => (availability === "ready" ? checkedParams : undefined)
  );
  const history = useSavedResults(
    () => (valid ? [input] : []),
    () => historyRevision,
    () => installed || __WGSE_MOCK_GUIDED__,
    new Set([hirisplexOp])
  );
  const lookup = $derived(history.forSource(input));
  const saved = $derived(resultFor(lookup, hirisplexOp));
  const exported = $derived(saved?.result?.outputs?.find(({ role }) => role === "hirisplex_s_csv"));

  $effect(() => {
    const file =
      assigned ?? (input ? findLibrarySourceByPath(catalog.people(), catalog.unassigned(), input)?.file : undefined);
    const inferred = input ? inferFileBuild(file, input) : undefined;
    const matched = inferred ? matchBuildChoice(inferred, hirisplexBuilds) : undefined;
    untrack(() => {
      if (buildManual) return;
      if (matched && (!build || buildAutoFilled)) {
        build = matched;
        buildAutoFilled = true;
      } else if (!matched && buildAutoFilled) {
        build = "";
        buildAutoFilled = false;
      }
    });
  });

  function chooseSource(path: string) {
    if (!person) {
      manual = path;
      return;
    }
    const file = files.find((item) => item.path === path);
    if (file) navigate(taskHref(hirisplexTask, { person, file }));
  }

  $effect(() => {
    if (check < 0) return;
    const controller = new AbortController();
    availability = "checking";
    void operationSchema(hirisplexOp, controller.signal)
      .then((description) => {
        if (!controller.signal.aborted) {
          schema = description;
          availability = description ? "ready" : "missing";
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) availability = "error";
      });
    return () => controller.abort();
  });

  $effect(() => {
    const key = submissionKey;
    const run = submission;
    if (!(run?.state === "submitted" && !run.terminal) && run?.state !== "uncertain") return;
    return (jobsStore?.watchJob ?? watchJob)(
      run.id,
      () => {},
      (terminal) => {
        if (submissions.get(key) !== run) return;
        submissions.set(key, { state: "submitted", id: run.id, terminal });
        if (terminal === "succeeded") history.retry();
      }
    );
  });

  async function start(event: SubmitEvent) {
    event.preventDefault();
    if (availability !== "ready" || !checks.ready || retrying) return;
    const key = submissionKey;
    const attempt = submission;
    if (attempt?.state === "retryable") {
      if (!installed) return;
      retrying = true;
      try {
        if (!(await checks.verify())) return;
        if (submissionKey !== key || submissions.get(key) !== attempt || availability !== "ready") return;
        await submit(key, attempt, true);
      } finally {
        retrying = false;
      }
    } else if (params && !locked) {
      await submit(key, {
        id: newJobId(),
        params,
        origin: { surface: "guided", people: person ? [person.name] : undefined },
      });
    }
  }

  async function submit(key: string, attempt: HirisPlexAttempt, retry = false) {
    const requestedId = installed ? attempt.id : undefined;
    submissions.set(key, { state: "pending" });
    try {
      const id = await startOperation(hirisplexOp, attempt.params, requestedId, attempt.origin);
      if (requestedId && id !== requestedId) throw new Error("Unexpected job ID");
      submissions.set(key, { state: "submitted", id });
    } catch (error) {
      const rejected = !retry && error instanceof RequestError && error.status < 500 && error.code !== "job_id_in_use";
      submissions.set(
        key,
        rejected
          ? {
              state: "rejected",
              code: error.code,
              ...(error.field ? { field: error.field } : {}),
              ...(error.path ? { path: error.path } : {}),
            }
          : { state: "uncertain", id: attempt.id, params: attempt.params, origin: attempt.origin }
      );
    }
  }

  async function checkSubmission() {
    const attempt = submission;
    if (!installed || attempt?.state !== "uncertain") return;
    const key = submissionKey;
    submissions.set(key, { ...attempt, state: "checking" });
    try {
      const { id, op, status } = await readJob(attempt.id, AbortSignal.timeout(10_000));
      if (op !== hirisplexOp) throw new Error("Unexpected job receipt");
      const terminal = status === "queued" || status === "running" ? undefined : status;
      submissions.set(key, { state: "submitted", id, terminal });
      if (terminal === "succeeded") history.retry();
    } catch (error) {
      const missing = error instanceof RequestError && error.status === 404 && error.code === "unknown_job";
      submissions.set(key, { ...attempt, state: missing ? "retryable" : "uncertain", checkFailed: !missing });
    }
  }
</script>

<article class="guided guided-task hirisplex">
  {@render header(message("next.tasks.hirisplex.name"), message("next.tasks.hirisplex.about"))}
  <SourceField
    regionLabel={message("next.ui.guided.convert.source-file")}
    label={message("next.data.recipe.input-file")}
    unavailable={person && !files.length ? message("next.guided.hirisplex.noSource") : undefined}
    person={sourcePerson}
    bind:input={() => source, chooseSource}
    accepts={acceptsHirisPlex}
    acceptsFile={(file: GenomeFile) => {
      const path = sourcePath(file);
      return Boolean(path && !file.compressed_copy_id && localPath(path) && acceptsHirisPlex(path));
    }}
    hint={message("next.guided.hirisplex.sourceHint")}
    manualHref={taskHref(hirisplexTask)}
  >
    {#if variants}<p class="guided-note">{message("next.guided.hirisplex.vcfLimit")}</p>
    {:else if isCfasta(input)}<p class="guided-note">{message("next.guided.hirisplex.cfastaLimit")}</p>{/if}
  </SourceField>

  <HirisPlexDisclosure />

  {#if saved?.result}
    <section class="sheet sheet-pad saved-export" aria-labelledby={`${id}-result`}>
      <h2 id={`${id}-result`}>{message("next.guided.hirisplex.saved")}</h2>
      {#if exported}<p><bdi>{outputName(exported.path)}</bdi></p>{/if}
      <a class="ui-button" data-size="small" href={jobLink(saved.id)}>
        {message("next.ui.guided.convert.view-saved-result")}
      </a>
      <HirisPlexCoverage result={saved.result} />
    </section>
  {:else if valid && (installed || __WGSE_MOCK_GUIDED__)}
    {#if lookup.state === "checking"}
      <small role="status">{message("next.ui.guided.ancestry.looking-for-saved-results-for-this")}</small>
    {:else if lookup.state === "unavailable"}
      <div>
        <p>{message("next.ui.guided.ancestry.saved-results-couldn-t-be-checked")}</p>
        <button class="ui-button" data-size="small" type="button" onclick={() => history.retry()}>
          {message("next.ui.routes.personAncestry.check-saved-results-again")}
        </button>
      </div>
    {/if}
  {/if}

  <form onsubmit={start}>
    <AllOptions>
      <fieldset class="guided-fields" disabled={locked}>
        <legend class="visually-hidden">{message("next.ui.guided.dnaTest.export-options")}</legend>
        {#if fields?.outdir}
          <label>
            {message("next.data.recipe.output-folder")}
            <input
              type="text"
              bind:value={outdir}
              placeholder={message("next.ui.guided.convert.server-default")}
              spellcheck="false"
              aria-invalid={Boolean(outdir.trim() && !localPath(outdir))}
            />
          </label>
        {/if}
        {#if fields?.build}
          <label>
            {message("next.ui.routes.reference.genome-build")}
            <select
              bind:value={build}
              onchange={() => {
                buildManual = true;
                buildAutoFilled = false;
              }}
            >
              <option value="">{message("next.data.recipe.use-detected-build")}</option>
              {#each hirisplexBuilds as assembly (assembly)}<option value={assembly}>
                  {choiceLabel(assembly)}
                </option>{/each}
            </select>
          </label>
        {/if}
        {#if alignment && fields?.ref}
          <label>
            {message("next.data.recipe.reference-fasta")}
            <input
              type="text"
              bind:value={ref}
              placeholder={message("next.ui.guided.convert.use-the-server-s-reference")}
              spellcheck="false"
              aria-invalid={Boolean(ref.trim() && !localPath(ref))}
            />
          </label>
        {/if}
        {#if variants && fields?.sample}
          <label>
            {message("next.data.recipe.vcf-sample")}
            <input
              type="text"
              bind:value={sample}
              placeholder={message("next.ui.guided.dnaTest.required-for-multi-sample-files")}
            />
          </label>
          <p class="guided-note">
            {message("next.guided.hirisplex.selectedSampleHistory")}
            <a href="/next/jobs">{message("next.ui.guided.guidedRun.open-jobs")}</a>
          </p>
        {/if}
        {#if (alignment || variants) && fields?.min_dp}
          <label>
            {message("next.guided.hirisplex.minReads")}
            <input
              type="number"
              min="0"
              max={alignment ? 250 : undefined}
              value={minDepth}
              placeholder="10"
              oninput={(event) => {
                minDepth = event.currentTarget.validity.badInput ? "invalid" : event.currentTarget.value;
              }}
            />
          </label>
          <p class="guided-note">{message("next.guided.hirisplex.minReadsHelp")}</p>
        {/if}
      </fieldset>
    </AllOptions>

    {#if submission?.state === "uncertain"}
      <div>
        <p role="alert">
          {message(
            submission.checkFailed
              ? "next.ui.guided.guidedRun.couldn-t-refresh-the-job-status"
              : "next.ui.guided.dnaTest.couldn-t-confirm-the-submission-check"
          )}
        </p>
        {#if installed}<button class="ui-button" data-size="small" type="button" onclick={checkSubmission}>
            {message("next.ui.guided.convertRun.check-submission")}
          </button>{/if}
      </div>
    {:else if submission?.state === "checking"}
      <p role="status">{message("next.ui.guided.dnaTest.looking-for-the-submitted-job")}</p>
    {:else if submission?.state === "retryable"}
      <p role="status">{message("next.ui.guided.dnaTest.the-server-hasn-t-recorded-this")}</p>
    {:else if submission?.state === "rejected"}
      <FailureNotice
        diagnostic={submission.code
          ? {
              code: submission.code,
              ...(submission.field && submission.path ? { field: submission.field, path: submission.path } : {}),
            }
          : undefined}
        fallback={message("next.ui.guided.guidedRun.the-server-rejected-these-settings-check")}
        op={hirisplexOp}
        announce="alert"
        inline
        onFolderAllowed={() => checks.recheck()}
      />
    {/if}
    <Preflight check={checks} op={hirisplexOp} part="notices" allowDownloads={false} />
    <section class="guided-action sticky-actions" aria-label={message("next.guided.hirisplex.action")}>
      <div class="guided-action-copy">
        <div class="guided-action-header">
          <strong>{message("next.guided.hirisplex.localOutput")}</strong>
        </div>
        <div class="guided-action-meta">
          {#if availability === "checking"}
            <small role="status">{message("next.ui.guided.guidedRun.checking-availability")}</small>
          {:else if availability === "missing"}
            <small role="status">{message("next.ui.guided.guidedRun.this-operation-isn-t-available-on")}</small>
          {:else if availability === "error"}
            <small role="alert">{message("next.ui.guided.guidedRun.couldn-t-check-whether-this-operation")}</small>
            <button
              class="ui-button"
              data-size="small"
              type="button"
              onclick={() => {
                check += 1;
              }}
            >
              {message("next.ui.guided.guidedRun.try-again")}
            </button>
          {:else if !locked && !params && input}
            <small>{message("next.ui.guided.dnaTest.check-the-source-and-settings-before")}</small>
          {:else}
            <Preflight check={checks} op={hirisplexOp} part="summary" compact />
          {/if}
        </div>
      </div>
      {#if jobId && saved?.id !== jobId}<a class="ui-button" data-size="small" href={jobLink(jobId)}>
          {message("next.ui.guided.guidedRun.view-job")}
        </a>{/if}
      <button
        class="ui-button"
        data-kind="primary"
        type="submit"
        disabled={retrying || !checkedParams || availability !== "ready" || !checks.ready}
      >
        {submission?.state === "pending"
          ? message("next.ui.guided.guidedRun.starting")
          : submission?.state === "retryable"
            ? message("next.ui.guided.convertRun.retry-this-submission")
            : message("next.guided.hirisplex.action")}
      </button>
    </section>
  </form>
</article>

<style>
  :global(.page):has(> .hirisplex) {
    display: flex;
    flex-direction: column;
  }
  .hirisplex {
    flex: 1;
  }
  .hirisplex form {
    display: contents;
  }
  .hirisplex :global(.task-options) {
    margin-block-start: 0;
  }
  .guided-fields > label {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
  }
  .guided-fields :is(input[type="text"], select) {
    max-inline-size: 100%;
  }
  .saved-export {
    display: grid;
    justify-items: start;
    gap: var(--sp-2);
    overflow-wrap: anywhere;
  }
  .saved-export :is(h2, p) {
    margin: 0;
  }
</style>
