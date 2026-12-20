<script lang="ts">
  import { message, plural } from "../locale.ts";
  import { text } from "../strings.ts";
  import { untrack } from "svelte";
  import { watchJob, type GenomeFile, type Person } from "../library.ts";
  import { sharedJobsStore } from "../jobs/store.svelte.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import type { TaskHeading } from "../tasks/guided-state.ts";
  import type { Draft } from "../tools/schema.ts";
  import AllOptions from "./AllOptions.svelte";
  import GuidedOptionFields from "./GuidedOptionFields.svelte";
  import { useGuidedOptions } from "./guided-options.svelte.ts";
  import { microarrayControls } from "./guided-options.ts";
  import SourceField from "./SourceField.svelte";
  import Segmented from "../components/Segmented.svelte";
  import Preflight from "./Preflight.svelte";
  import MicroarrayFormatMatrix from "./MicroarrayFormatMatrix.svelte";
  import { useMicroarrayResources } from "./microarray-resources.svelte.ts";
  import { usePreflight } from "./preflight.svelte.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { JobRequestError, type JobsApi } from "../jobs/api.ts";
  import { newJobId } from "../tools/api.ts";
  import {
    aadrSampleIdError,
    acceptsDna,
    defaultDnaOptions,
    dnaRequest,
    dnaSourcePath,
    filterEnabledFormats,
    hasAadrFormat,
    isDfasta,
    isVcf,
    microarrayOutputPreview,
    microarrayResourceError,
    type DnaAttempt,
    type DnaExportOptions,
    type DnaSubmission,
  } from "./dna-test.ts";
  import { jobLink, localPath, offersOperation, RequestError, startOperation } from "./operations.ts";
  import { navigate } from "../router.ts";
  import { taskHref } from "../tasks/routes.ts";
  import "./guided.css";

  const jobsStore = sharedJobsStore();

  let {
    header,
    person,
    fileId,
    formKey,
    sources,
    submissions,
    api,
    demo,
  }: {
    header: TaskHeading;
    person?: Person;
    fileId?: string;
    formKey: string;
    sources: Map<string, string>;
    submissions: Map<string, DnaSubmission>;
    api: JobsApi;
    demo: boolean;
  } = $props();
  let available = $state<"checking" | "ready" | "missing" | "error">("checking");
  let checking = $state(0);
  let resending = $state(false);
  const resources = useMicroarrayResources({ onResourceUpdate: () => preflight.recheck() });
  const title = $derived(person ? message("next.guided.dna.personTitle", { person: person.name }) : text.dnaTest);
  const selectableFiles = $derived(
    person?.files
      .flatMap((file) => {
        const path = dnaSourcePath(file);
        return path && file.status === "ready" && localPath(path) && acceptsDna(path) ? [{ ...file, path }] : [];
      })
      .sort((a, b) => Number(Boolean(fileIssue(a))) - Number(Boolean(fileIssue(b)))) ?? []
  );
  const usableFiles = $derived(selectableFiles.filter((file) => !file.compressed_copy_id && !fileIssue(file)));
  const linkedInput = $derived(
    person && fileId ? (selectableFiles.find((file) => file.id === fileId)?.path ?? "") : undefined
  );
  const initialInput = untrack(() => linkedInput ?? sources.get(formKey) ?? "");
  let input = $state(initialInput);
  let options = $state<DnaExportOptions>(
    untrack(() => savedOptions(initialInput) ?? { ...defaultDnaOptions, selected: [...defaultDnaOptions.selected] })
  );
  let optionsOpen = $state(false);
  const advanced = useGuidedOptions({
    op: "microarray/make",
    slug: "microarray",
    enabled: () => optionsOpen || Boolean(Object.keys(options.advanced ?? {}).length),
    curated: () => microarrayControls,
    drafts: () => options.advanced ?? {},
  });
  const sourcePerson = $derived(person && { ...person, files: selectableFiles });
  const activeSelected = $derived(
    filterEnabledFormats(options.selected, { aadr2mInstalled: resources.aadr2mInstalled })
  );
  const submission = $derived(submissions.get(input.trim()));
  const locked = $derived(submission !== undefined && submission.state !== "rejected");
  const formatsError = $derived(
    submission?.state === "resend"
      ? microarrayResourceError(submission.params.formats, {
          aadr2mInstalled: resources.aadr2mInstalled,
          checkFailed: resources.refreshFailed,
        })
      : !locked
        ? microarrayResourceError(options.selected, {
            aadr2mInstalled: resources.aadr2mInstalled,
            checkFailed: resources.refreshFailed,
          })
        : undefined
  );
  const params = $derived(
    formatsError || (person && !selectableFiles.some((file) => file.path === input))
      ? undefined
      : advanced.extend(dnaRequest({ input, ...options, aadr2mInstalled: resources.aadr2mInstalled }))
  );
  const preflightParams = $derived(
    available !== "ready"
      ? undefined
      : !locked
        ? params
        : submission?.state === "resend" && !formatsError
          ? submission.params
          : undefined
  );
  const preflight = usePreflight(
    () => "microarray/make",
    () => preflightParams
  );
  const retainsCombinedKit = $derived(
    preflight.current?.state === "checked" ? preflight.current.estimate.retains_combined_kit : undefined
  );
  const outputPreview = $derived(microarrayOutputPreview(activeSelected, retainsCombinedKit));
  const previewText = $derived(
    outputPreview.items.length <= 5
      ? outputPreview.items.join(" · ")
      : `${outputPreview.items.slice(0, 4).join(" · ")} · +${outputPreview.items.length - 4}`
  );
  const hasOutputs = $derived(outputPreview.totalFiles > 0);
  const previewHeadline = $derived.by(() => {
    const parts: string[] = [];
    if (outputPreview.kitCount) {
      parts.push(
        plural(
          {
            one: "next.ui.guided.dnaTest.kit-file-count.one",
            other: "next.ui.guided.dnaTest.kit-file-count.other",
          },
          outputPreview.kitCount
        )
      );
    }
    if (outputPreview.researchPanelCount) {
      parts.push(
        plural(
          {
            one: "next.ui.guided.dnaTest.aadr-panel-count.one",
            other: "next.ui.guided.dnaTest.aadr-panel-count.other",
          },
          outputPreview.researchPanelCount,
          { files: outputPreview.researchFileCount }
        )
      );
    }
    return parts.length ? parts.join(" · ") : message("next.ui.guided.dnaTest.choose-at-least-one-format");
  });
  const aadrSelected = $derived(hasAadrFormat(activeSelected));
  const aadrSampleError = $derived(aadrSelected ? aadrSampleIdError(options.aadrSampleId) : undefined);

  function savedOptions(path: string) {
    const saved = submissions.get(path.trim())?.options;
    return saved && { ...saved, selected: [...saved.selected], advanced: saved.advanced && { ...saved.advanced } };
  }

  function setInput(path: string, remember = true) {
    if (path === input) return;
    input = path;
    if (remember) sources.set(formKey, path);
    options = savedOptions(path) ?? { ...options, sample: "", reference: "", advanced: undefined };
  }

  function chooseInput(path: string) {
    setInput(path);
    const file = fileId && selectableFiles.find((item) => item.path === path);
    if (person && file && file.id !== fileId) navigate(taskHref("microarray", { person, file }));
  }

  $effect(() => {
    const path = linkedInput;
    untrack(() => setInput(path ?? sources.get(formKey) ?? "", false));
  });

  $effect(() => {
    const files = selectableFiles;
    const usable = usableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) {
        setInput(!fileId && usable.length === 1 ? (usable[0]?.path ?? "") : "");
      }
    });
  });

  $effect(() => {
    const source = input.trim();
    const job = submission;
    if (job?.state !== "submitted" || job.terminal) return;
    return (jobsStore?.watchJob ?? watchJob)(
      job.id,
      () => {},
      (terminal) => {
        if (submissions.get(source) === job) submissions.set(source, { ...job, terminal });
      }
    );
  });

  $effect(() => {
    if (checking >= 0) {
      const controller = new AbortController();
      available = "checking";
      void offersOperation("microarray/make", controller.signal)
        .then((offered) => {
          if (!controller.signal.aborted) available = offered ? "ready" : "missing";
        })
        .catch(() => {
          if (!controller.signal.aborted) available = "error";
        });
      return () => controller.abort();
    }
  });

  function run(event: SubmitEvent) {
    event.preventDefault();
    if (available !== "ready" || !params || formatsError || locked || !preflight.ready) return;
    void submit(input.trim(), { id: newJobId(), options: $state.snapshot(options), params });
  }

  async function submit(source: string, attempt: DnaAttempt, retry = false) {
    submissions.set(source, { ...attempt, state: "pending" });
    try {
      const id = await startOperation("microarray/make", attempt.params, demo ? undefined : attempt.id, {
        surface: "guided",
        people: person ? [person.name] : undefined,
      });
      if (!demo && id !== attempt.id) throw new Error("Unexpected job ID");
      submissions.set(source, { state: "submitted", id, options: attempt.options });
    } catch (cause) {
      submissions.set(
        source,
        retry || !(cause instanceof RequestError) || cause.status >= 500 || cause.code === "job_id_in_use"
          ? { ...attempt, state: "uncertain" }
          : {
              state: "rejected",
              pathNotAllowed: cause.code === "path_not_allowed",
              ...(cause.field ? { field: cause.field } : {}),
              ...(cause.path ? { path: cause.path } : {}),
              options: attempt.options,
            }
      );
    }
  }

  async function findSubmission() {
    const attempt = submission;
    if (resending || (attempt?.state !== "uncertain" && attempt?.state !== "resend")) return;
    const source = input.trim();
    submissions.set(source, { ...attempt, state: "checking" });
    try {
      const job = await api.get(attempt.id, AbortSignal.timeout(20_000));
      if (job.id !== attempt.id || job.op !== "microarray/make") throw new Error("Unexpected job receipt");
      const { status } = job;
      submissions.set(source, {
        state: "submitted",
        id: job.id,
        options: attempt.options,
        terminal: status === "queued" || status === "running" ? undefined : status,
      });
    } catch (failure) {
      const missing = failure instanceof JobRequestError && failure.code === "unknown_job";
      if (missing) await resources.refresh();
      const current = submissions.get(source);
      if (current?.state === "checking" && current.id === attempt.id) {
        submissions.set(source, { ...attempt, state: missing ? "resend" : "uncertain" });
      }
    }
  }

  async function resend() {
    const source = input.trim();
    const attempt = submission;
    if (resending || attempt?.state !== "resend" || available !== "ready" || formatsError || !preflight.ready) return;
    resending = true;
    try {
      const refreshed = await resources.refresh();
      if (input.trim() !== source || submissions.get(source) !== attempt || available !== "ready") return;
      if (
        microarrayResourceError(attempt.params.formats, {
          aadr2mInstalled: resources.aadr2mInstalled,
          checkFailed: resources.refreshFailed || !refreshed,
        })
      ) {
        return;
      }
      if (!(await preflight.verify())) return;
      if (input.trim() !== source || submissions.get(source) !== attempt || available !== "ready") return;
    } finally {
      resending = false;
    }
    await submit(source, attempt, true);
  }
</script>

<article class="guided guided-task">
  {@render header(title, message("next.ui.guided.dnaTest.make-raw-data-files-in-dna"))}

  <SourceField
    regionLabel={message("next.ui.guided.dnaTest.source-file")}
    unavailable={person && !selectableFiles.length
      ? message("next.ui.guided.dnaTest.no-ready-genome-file-is-assigned")
      : undefined}
    person={sourcePerson}
    bind:input={() => input, chooseInput}
    accepts={acceptsDna}
    acceptsFile={(file: GenomeFile) => {
      const path = dnaSourcePath(file);
      return Boolean(path && localPath(path) && acceptsDna(path));
    }}
    hint={message("next.ui.guided.dnaTest.absolute-path-to-a-bam-cram")}
    manualHref={taskHref("microarray")}
  >
    <p class="source-caveat">{message("next.coverage.markerCaveat")}</p>
  </SourceField>

  <details class="guided-more">
    <summary>{message("next.ui.guided.dnaTest.what-are-dna-test-files-for")}</summary>
    <p>
      {message("next.ui.guided.dnaTest.testing-companies-such-as-andme-ancestrydna")}
    </p>
    <p>
      {message("next.ui.guided.dnaTest.wgs-extract-builds-marker-tables-from")}
    </p>
    <p>{message("next.ui.guided.dnaTest.uploading-shares-the-person-s-genotypes")}</p>
  </details>

  <form onsubmit={run}>
    <fieldset>
      <legend id="dna-test-formats-legend">{message("next.ui.guided.dnaTest.which-formats-do-you-need")}</legend>
      <MicroarrayFormatMatrix
        id="dna-test-formats"
        labelledBy="dna-test-formats-legend"
        describedBy={formatsError ? "dna-test-formats-error" : undefined}
        invalid={Boolean(formatsError)}
        selected={options.selected}
        {retainsCombinedKit}
        disabled={locked}
        {resources}
        showOfflineLink
        onchange={(next: string[]) => {
          options.selected = next;
        }}
      />
      {#if formatsError}
        <p id="dna-test-formats-error" class="field-error" role="alert">{formatsError}</p>
      {/if}
      <p class="guided-note">
        {message("next.ui.guided.dnaTest.each-format-has-its-own-marker")}
      </p>
    </fieldset>

    <AllOptions bind:open={optionsOpen}>
      <fieldset class="guided-fields" disabled={locked}>
        <legend class="guided-visually-hidden">{message("next.ui.guided.dnaTest.export-options")}</legend>
        <div class="guided-segment">
          <span>{message("next.ui.guided.dnaTest.a-t-and-c-g-markers")}</span>
          <Segmented
            label={message("next.ui.guided.dnaTest.a-t-and-c-g-markers")}
            value={options.strand}
            options={[
              { value: "", label: message("next.ui.guided.dnaTest.default") },
              { value: "keep", label: "Keep" },
              { value: "no-call", label: "Leave blank" },
            ] as const}
            change={(value: DnaExportOptions["strand"]) => {
              options.strand = value;
            }}
          />
        </div>
        {#if !isDfasta(input)}
          <label>
            {message("next.ui.guided.dnaTest.minimum-genotype-quality")}
            <input
              type="number"
              min="0"
              placeholder={message("next.ui.guided.dnaTest.default")}
              bind:value={options.quality}
            />
          </label>
          <label>
            {message("next.ui.guided.dnaTest.minimum-depth")}
            <input
              type="number"
              min="0"
              placeholder={message("next.ui.guided.dnaTest.default")}
              bind:value={options.depth}
            />
          </label>
        {/if}
        <label>
          {message("next.ui.guided.dnaTest.explain-blanks")} <input type="checkbox" bind:checked={options.reasons} />
        </label>
        <label>
          {message("next.ui.guided.dnaTest.reference-fasta")}
          <input
            type="text"
            bind:value={options.reference}
            placeholder={message("next.ui.guided.dnaTest.automatic-unless-specified")}
            spellcheck="false"
          />
        </label>
        {#if isVcf(input)}
          <label>
            {message("next.ui.guided.dnaTest.vcf-sample")}
            <input
              type="text"
              bind:value={options.sample}
              placeholder={message("next.ui.guided.dnaTest.required-for-multi-sample-files")}
            />
          </label>
        {/if}
        {#if aadrSelected}
          <label>
            {message("next.ui.guided.dnaTest.aadr-sample-label")}
            <input
              type="text"
              bind:value={options.aadrSampleId}
              placeholder="sample"
              spellcheck="false"
              aria-invalid={Boolean(aadrSampleError)}
              aria-describedby={aadrSampleError ? "dna-test-aadr-sample-error" : undefined}
            />
          </label>
          {#if aadrSampleError}
            <p id="dna-test-aadr-sample-error" class="field-error" role="alert">{aadrSampleError}</p>
          {/if}
          <div class="guided-segment">
            <span>{message("next.ui.guided.dnaTest.aadr-metadata-sex")}</span>
            <Segmented
              label={message("next.ui.guided.dnaTest.aadr-metadata-sex")}
              value={options.aadrSex ?? ""}
              options={[
                { value: "", label: message("next.ui.guided.dnaTest.aadr-metadata-sex-default") },
                { value: "U", label: "U" },
                { value: "M", label: "M" },
                { value: "F", label: "F" },
              ] as const}
              change={(value: NonNullable<DnaExportOptions["aadrSex"]>) => {
                options.aadrSex = value;
              }}
            />
          </div>
        {/if}
      </fieldset>
      <GuidedOptionFields
        options={advanced}
        drafts={options.advanced ?? {}}
        disabled={locked}
        update={(name: string, value: Draft) => {
          options.advanced = { ...options.advanced, [name]: value };
        }}
      />
    </AllOptions>

    {#if submission?.state === "uncertain"}
      <p role="alert">{message("next.ui.guided.dnaTest.couldn-t-confirm-the-submission-check")}</p>
      {#if !demo}<button type="button" onclick={findSubmission}>
          {message("next.ui.guided.dnaTest.find-submitted-job")}
        </button>{/if}
      <a href="/next/jobs">{message("next.ui.guided.dnaTest.open-jobs")}</a>
    {:else if submission?.state === "checking"}
      <p role="status">{message("next.ui.guided.dnaTest.looking-for-the-submitted-job")}</p>
    {:else if submission?.state === "resend"}
      <p role="status">{message("next.ui.guided.dnaTest.the-server-hasn-t-recorded-this")}</p>
      {#if !demo}<button type="button" disabled={resending} onclick={findSubmission}>
          {message("next.ui.guided.dnaTest.find-submitted-job")}
        </button>{/if}
      <button
        type="button"
        disabled={resending || available !== "ready" || Boolean(formatsError) || !preflight.ready}
        onclick={() => void resend()}
      >
        {message("next.ui.guided.dnaTest.resend-export")}
      </button>
    {:else if submission?.state === "rejected"}
      <FailureNotice
        diagnostic={submission.pathNotAllowed
          ? {
              code: "path_not_allowed",
              message: message("next.ui.guided.dnaTest.the-input-or-output-is-outside"),
              ...(submission.field ? { field: submission.field } : {}),
              ...(submission.path ? { path: submission.path } : {}),
            }
          : undefined}
        fallback={message("next.ui.guided.dnaTest.the-server-rejected-these-settings-check")}
        op="microarray/make"
        inline
        announce="alert"
        onFolderAllowed={() => preflight.recheck()}
      />
    {/if}
    <Preflight
      check={preflight}
      op="microarray/make"
      part="notices"
      {params}
      origin={{ surface: "guided", people: person ? [person.name] : undefined }}
      {api}
      disabled={locked || available !== "ready"}
      onStarted={(id: string) => {
        submissions.set(input.trim(), { state: "submitted", id, options: $state.snapshot(options) });
      }}
    />
    <div class="guided-action sticky-actions">
      <section class="guided-action-copy" aria-label={message("next.ui.guided.dnaTest.output-preview")}>
        <div class="guided-action-header">
          <strong>{previewHeadline}</strong>
          {#if hasOutputs}
            <small>
              {previewText}{options.reasons ? message("next.ui.guided.dnaTest.blank-call-table") : ""}
            </small>
          {/if}
        </div>
        <div class="guided-action-meta">
          {#if hasOutputs}
            <small class="guided-destination">{message("next.context.exportDestination")}</small>
          {/if}
          {#if available === "checking"}<small role="status">
              {message("next.ui.guided.dnaTest.checking-export-availability")}
            </small>
          {:else if available === "missing"}<small role="status">
              {message("next.ui.guided.dnaTest.dna-test-export-isn-t-available")}
            </small>
          {:else if available === "error"}
            <small role="alert">{message("next.ui.guided.dnaTest.couldn-t-check-whether-dna-test")}</small>
            <button
              class="ui-button"
              data-size="small"
              type="button"
              onclick={() => {
                checking += 1;
              }}
            >
              {message("next.ui.guided.dnaTest.try-again")}
            </button>
          {:else if (!locked || submission?.state === "resend") && hasOutputs}
            {#if !formatsError && (submission?.state === "resend" || params)}<Preflight
                check={preflight}
                op="microarray/make"
                compact
                part="summary"
              />
            {:else}<small>{message("next.ui.guided.dnaTest.check-the-source-and-settings-before")}</small>{/if}
          {/if}
        </div>
      </section>
      {#if submission?.state === "submitted"}
        <a class="ui-button" data-kind="primary" href={jobLink(submission.id)}>
          {submission.terminal === "succeeded"
            ? message("next.ui.guided.dnaTest.view-result")
            : message("next.ui.guided.dnaTest.view-job")}
        </a>
        {#if submission.terminal}
          <button class="ui-button" data-kind="quiet" type="button" onclick={() => submissions.delete(input.trim())}>
            {message("next.ui.guided.dnaTest.start-a-new-export")}
          </button>
        {/if}
      {:else}
        <button
          class="ui-button"
          data-kind="primary"
          type="submit"
          disabled={!params || Boolean(formatsError) || locked || available !== "ready" || !preflight.ready}
        >
          {submission?.state === "pending"
            ? message("next.ui.guided.dnaTest.starting")
            : message("next.ui.guided.dnaTest.make-the-files")}
        </button>
      {/if}
    </div>
  </form>
</article>

<style>
  .source-caveat {
    margin-block: 6px 0;
    color: var(--c-text-2);
    font-size: 13px;
  }
  .field-error {
    margin: 0;
    color: var(--c-danger);
    font-size: 13px;
  }
  input[aria-invalid="true"] {
    border-color: var(--c-danger);
  }
</style>
