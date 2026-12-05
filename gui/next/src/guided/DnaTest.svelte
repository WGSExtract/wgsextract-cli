<script lang="ts">
  import { untrack } from "svelte";
  import { message } from "../locale.ts";
  import { watchJob, type Person } from "../library.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import SourceField from "./SourceField.svelte";
  import Segmented from "../components/Segmented.svelte";
  import EstimateSummary from "./EstimateSummary.svelte";
  import Preflight from "./Preflight.svelte";
  import { usePreflight } from "./preflight.svelte.ts";
  import { JobRequestError, type JobsApi } from "../jobs/api.ts";
  import { newJobId } from "../tools/api.ts";
  import {
    acceptsDna,
    chips,
    defaultDnaOptions,
    destinations,
    dnaRequest,
    dnaSourcePath,
    isVcf,
    type DnaAttempt,
    type DnaExportOptions,
    type DnaSubmission,
  } from "./dna-test.ts";
  import { jobLink, localPath, offersOperation, RequestError, startOperation } from "./operations.ts";
  import "./guided.css";

  let {
    person,
    formKey,
    sources,
    submissions,
    api,
    demo,
  }: {
    person?: Person;
    formKey: string;
    sources: Map<string, string>;
    submissions: Map<string, DnaSubmission>;
    api: JobsApi;
    demo: boolean;
  } = $props();
  const initialInput = untrack(() => sources.get(formKey) ?? "");
  let input = $state(initialInput);
  let options = $state<DnaExportOptions>(untrack(() => savedOptions(initialInput) ?? defaultDnaOptions));
  let available = $state<"checking" | "ready" | "missing" | "error">("checking");
  let checking = $state(0);
  const title = $derived(person ? `DNA-test files for ${person.name}` : "DNA-test files");
  const selectableFiles = $derived(
    person?.files
      .flatMap((file) => {
        const path = dnaSourcePath(file);
        return path && file.status === "ready" && localPath(path) && acceptsDna(path) ? [{ ...file, path }] : [];
      })
      .sort((a, b) => Number(Boolean(fileIssue(a))) - Number(Boolean(fileIssue(b)))) ?? []
  );
  const sourcePerson = $derived(person && { ...person, files: selectableFiles });
  const params = $derived(
    person && !selectableFiles.some((file) => file.path === input) ? undefined : dnaRequest({ input, ...options })
  );
  const submission = $derived(submissions.get(input.trim()));
  const locked = $derived(submission !== undefined && submission.state !== "rejected");
  const preflight = usePreflight(
    () => "microarray",
    () => (available === "ready" && !locked ? params : undefined)
  );
  const outputFormats = $derived(
    destinations
      .filter((item) => options.selected.includes(item.key))
      .map((item) =>
        item.key === "myheritage" ? (chips.find((value) => value.value === options.chip)?.name ?? item.name) : item.name
      )
  );
  const addsCombined = $derived(outputFormats.length > 0 && !options.selected.includes("all"));
  const fileCount = $derived(outputFormats.length + Number(addsCombined));
  const chipOptions = chips.map(({ value, name }) => ({ value, label: name.replace("MyHeritage: ", "") }));

  function savedOptions(path: string) {
    const saved = submissions.get(path.trim())?.options;
    return saved && { ...saved, selected: [...saved.selected] };
  }

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    sources.set(formKey, path);
    options = savedOptions(path) ?? { ...options, sample: "", reference: "" };
  }

  $effect(() => {
    const files = selectableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) setInput(files[0]?.path ?? "");
    });
  });

  $effect(() => {
    const source = input.trim();
    const job = submission;
    if (job?.state !== "submitted" || job.terminal) return;
    return watchJob(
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
      void offersOperation("microarray", controller.signal)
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
    if (available !== "ready" || !params || locked || !preflight.ready) return;
    void submit(input.trim(), { id: newJobId(), options: $state.snapshot(options), params });
  }

  async function submit(source: string, attempt: DnaAttempt, retry = false) {
    submissions.set(source, { ...attempt, state: "pending" });
    try {
      const id = await startOperation("microarray", attempt.params, demo ? undefined : attempt.id);
      if (!demo && id !== attempt.id) throw new Error("Unexpected job ID");
      submissions.set(source, { state: "submitted", id, options: attempt.options });
    } catch (cause) {
      submissions.set(
        source,
        retry || !(cause instanceof RequestError) || cause.status >= 500 || cause.code === "job_id_in_use"
          ? { ...attempt, state: "uncertain" }
          : { state: "rejected", pathNotAllowed: cause.code === "path_not_allowed", options: attempt.options }
      );
    }
  }

  async function findSubmission() {
    const attempt = submission;
    if (attempt?.state !== "uncertain") return;
    const source = input.trim();
    submissions.set(source, { ...attempt, state: "checking" });
    try {
      const job = await api.get(attempt.id, AbortSignal.timeout(20_000));
      if (job.id !== attempt.id || job.op !== "microarray") throw new Error("Unexpected job receipt");
      const { status } = job;
      submissions.set(source, {
        state: "submitted",
        id: job.id,
        options: attempt.options,
        terminal: status === "queued" || status === "running" ? undefined : status,
      });
    } catch (failure) {
      const missing = failure instanceof JobRequestError && failure.code === "unknown_job";
      submissions.set(source, { ...attempt, state: missing ? "resend" : "uncertain" });
    }
  }
</script>

<article class="guided guided-task">
  <header class="heading">
    <div>
      <h1>{title}</h1>
      <p>
        Make raw-data files in DNA-test formats. WGS Extract saves them locally; check each service’s rules before
        sharing.
      </p>
    </div>
  </header>

  <section aria-label="Source file">
    {#if person && !selectableFiles.length}<p>No ready genome file is assigned to this person.</p>{/if}
    <SourceField
      person={sourcePerson}
      bind:input={() => input, setInput}
      accepts={acceptsDna}
      hint="Absolute path to a BAM, CRAM or VCF"
      manualHref="#dna-test"
    />
    <p class="source-caveat">{message("next.coverage.markerCaveat")}</p>
  </section>

  <details class="guided-more">
    <summary>What are DNA-test files for?</summary>
    <p>
      Testing companies such as 23andMe, AncestryDNA and MyHeritage use chips to read selected markers rather than your
      whole genome. Matching sites compare these files to find relatives who share stretches of DNA with you.
    </p>
    <p>
      WGS Extract builds marker tables from usable genotypes and leaves unread or uncertain positions blank. Making a
      file here does not guarantee a service will accept it or find relatives.
    </p>
    <p>Uploading shares the person’s genotypes with that company: read its privacy terms first.</p>
  </details>

  <form onsubmit={run}>
    <fieldset disabled={locked}>
      <legend>Which formats do you need?</legend>
      <div class="sheet guided-choices">
        {#each destinations as item (item.key)}
          {#if item.key === "23andme_v5"}<div class="guided-divider">Other file formats</div>{/if}
          <label class="guided-choice">
            <input type="checkbox" bind:group={options.selected} value={item.key} />
            <span class="choice-copy"><strong>{item.name}</strong><small>{item.description}</small></span>
            <small class="choice-meta">
              {["23andme_v5", "ancestry_v2"].includes(item.key) ? "Tool format" : "1 file"}
            </small>
          </label>
        {/each}
      </div>

      <style>
        .source-caveat {
          margin-block: 6px 0;
          color: var(--c-text-2);
          font-size: 13px;
        }
      </style>
      <p class="guided-note">
        Each format has its own marker list. This export does not validate whether a service will accept the file.
      </p>
    </fieldset>

    <details class="guided-more">
      <summary>More options</summary>
      <fieldset class="guided-fields" disabled={locked}>
        <legend class="guided-visually-hidden">Export options</legend>
        <div class="guided-segment">
          <span>MyHeritage chip version</span>
          <Segmented
            label="MyHeritage chip version"
            value={options.chip}
            options={chipOptions}
            change={(value: DnaExportOptions["chip"]) => {
              options.chip = value;
            }}
            disabled={!options.selected.includes("myheritage")}
          />
        </div>
        <div class="guided-segment">
          <span>A/T and C/G markers</span>
          <Segmented
            label="A/T and C/G markers"
            value={options.strand}
            options={[
              { value: "", label: "Server default" },
              { value: "keep", label: "Keep" },
              { value: "no-call", label: "Leave blank" },
            ] as const}
            change={(value: DnaExportOptions["strand"]) => {
              options.strand = value;
            }}
          />
        </div>
        <label>
          Minimum genotype quality <input type="number" min="0" placeholder="Default" bind:value={options.quality} />
        </label>
        <label>Minimum depth <input type="number" min="0" placeholder="Default" bind:value={options.depth} /></label>
        <label>Explain blanks <input type="checkbox" bind:checked={options.reasons} /></label>
        <label>
          Reference FASTA <input
            type="text"
            bind:value={options.reference}
            placeholder="Automatic unless specified"
            spellcheck="false"
          />
        </label>
        {#if isVcf(input)}
          <label>
            VCF sample <input type="text" bind:value={options.sample} placeholder="Required for multi-sample files" />
          </label>
        {/if}
      </fieldset>
    </details>

    {#if submission?.state === "uncertain"}
      <p role="alert">Couldn’t confirm the submission. Check for this run before starting another.</p>
      {#if !demo}<button type="button" onclick={findSubmission}>Find submitted job</button>{/if}
      <a href="#jobs">Open Jobs</a>
    {:else if submission?.state === "checking"}
      <p role="status">Looking for the submitted job…</p>
    {:else if submission?.state === "resend"}
      <p role="status">The server hasn’t recorded this run. You can resend it using the same job ID.</p>
      <button
        type="button"
        onclick={() => {
          if (submission?.state === "resend") void submit(input.trim(), submission, true);
        }}
      >
        Resend export
      </button>
    {:else if submission?.state === "rejected"}
      <p role="alert">
        {submission.pathNotAllowed
          ? "The input or output is outside the server’s allowed folders."
          : "The server rejected these settings. Check the source file and options."}
      </p>
    {/if}
    <Preflight check={preflight} op="microarray" part="notices" />
    <div class="guided-action sticky-actions">
      <section class="guided-action-copy" aria-label="Output preview">
        <strong>
          {fileCount ? `${fileCount} ${fileCount === 1 ? "kit file" : "kit files"}` : "Choose at least one format"}
        </strong>
        {#if fileCount}
          <small>
            {[...outputFormats, ...(addsCombined ? ["CombinedKit v5"] : [])].join(" · ")}{options.reasons
              ? " · blank-call table"
              : ""}
          </small>
          <small class="guided-destination">{message("next.context.exportDestination")}</small>
          {#if !locked}<EstimateSummary check={preflight} />{/if}
        {/if}
        {#if available === "checking"}<small role="status">Checking export availability…</small>
        {:else if available === "missing"}<small role="status">DNA-test export isn’t available on this server.</small>
        {:else if available === "error"}
          <small role="alert">Couldn’t check whether DNA-test export is available.</small>
          <button
            class="ui-button"
            data-size="small"
            type="button"
            onclick={() => {
              checking += 1;
            }}
          >
            Try again
          </button>
        {:else if !locked && fileCount}
          {#if params}<Preflight check={preflight} op="microarray" compact part="summary" />
          {:else}<small>Check the source and settings before starting.</small>{/if}
        {/if}
      </section>
      {#if submission?.state === "submitted"}
        <a class="ui-button" data-kind="primary" href={jobLink(submission.id)}>
          {submission.terminal === "succeeded" ? "View result" : "View job"}
        </a>
        {#if submission.terminal}
          <button class="ui-button" data-kind="quiet" type="button" onclick={() => submissions.delete(input.trim())}>
            Start a new export
          </button>
        {/if}
      {:else}
        <button
          class="ui-button"
          data-kind="primary"
          type="submit"
          disabled={!params || locked || available !== "ready" || !preflight.ready}
        >
          {submission?.state === "pending" ? "Starting…" : "Make the files"}
        </button>
      {/if}
    </div>
  </form>
</article>
