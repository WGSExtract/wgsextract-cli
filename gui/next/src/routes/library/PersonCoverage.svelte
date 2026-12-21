<script lang="ts">
  import ChromosomeDepth from "../../coverage/ChromosomeDepth.svelte";
  import SequencingDetails from "../../coverage/SequencingDetails.svelte";
  import type { SavedResult } from "../../guided/saved-results-fetch.ts";
  import { coverageState, formatDepth, measuredChromosomes } from "../../coverage/model.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { jobHref, bytes } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { sampleSex } from "../../sample-sex.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { buildReference, fileHref } from "./model.ts";
  import { canCalculateCoverage } from "./person-calc.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";
  import { pickBestOriginResult } from "./file-origin.ts";

  let {
    results = [],
    showSex = true,
    showReference = true,
    showSize = true,
    collapseSequencingDetails = true,
    files,
    file,
    person,
    select,
    installed = false,
    showSource = true,
    linkFile = false,
    calc,
    api,
    onSubmitted,
    heading = $bindable(),
  }: {
    results?: SavedResult[];
    showSex?: boolean;
    showReference?: boolean;
    showSize?: boolean;
    collapseSequencingDetails?: boolean;
    files: GenomeFile[];
    file: GenomeFile;
    person?: Person;
    select: (id: string) => void;
    installed?: boolean;
    showSource?: boolean;
    linkFile?: boolean;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
    heading?: HTMLHeadingElement;
  } = $props();
  const { remote } = desktopLocation();
  const coverage = $derived(file.coverage);
  let linkedJob = $state<SavedResult>();
  const originJobId = $derived(pickBestOriginResult(results)?.jobId);
  const originJob = $derived(results.find((job) => job.id === originJobId));
  const storedJob = $derived(
    results.find((job) => job.id === coverage?.job_id && job.op === "qc/coverage" && job.status === "succeeded")
  );
  const detailsJob = $derived(
    storedJob ?? (linkedJob?.id === coverage?.job_id ? linkedJob : undefined) ?? (!coverage ? originJob : undefined)
  );
  $effect(() => {
    linkedJob = undefined;
    const id = coverage?.job_id;
    if (!id || storedJob || !api || remote()) return;
    const request = new AbortController();
    void api
      .get(id, request.signal)
      .then((job) => {
        if (!request.signal.aborted && job.id === id && job.op === "qc/coverage" && job.status === "succeeded")
          linkedJob = job;
      })
      .catch(() => {
        /* Keep the stored coverage summary when its receipt is unavailable. */
      });
    return () => request.abort();
  });
  const optionsHref = $derived(toolTaskHref("coverage", { person, file }));
  const canLaunch = $derived(Boolean(calc && canCalculateCoverage(file, installed, remote())));
  const scopeKey = $derived(`${person?.id ?? "unassigned"}:${file.id}`);
  const calcState = $derived(calc ? calc.stateFor("qc/coverage", scopeKey, file.path) : undefined);
  const status = $derived(
    coverage
      ? message(coverage.sampled ? "next.coverage.sampled" : "next.coverage.measured")
      : coverageState(file.depth, file.depth_estimated)
  );
  const evidence = $derived(file.sex_evidence ?? (person ? sampleSex(person) : undefined));
  const hasSexDepths = $derived.by(() => {
    if (evidence?.value.toLowerCase() !== "male" || (!evidence.declared && evidence.confidence === "low")) return false;
    const names = measuredChromosomes(coverage?.chromosomes ?? []).map(({ name }) => name.replace(/^chr/i, ""));
    return names.includes("X") && names.includes("Y") && names.some((name) => /^\d+$/.test(name));
  });
  const sexDepthNote = $derived(hasSexDepths ? message("next.coverage.maleChromosomes") : undefined);
  const hasFemaleYDepth = $derived.by(() => {
    if (evidence?.value.toLowerCase() !== "female" || (!evidence.declared && evidence.confidence === "low")) {
      return false;
    }
    return measuredChromosomes(coverage?.chromosomes ?? []).some(
      ({ name, depth }) => /^(?:chr)?y$/i.test(name) && depth > 0
    );
  });
  const femaleYNote = $derived(
    hasFemaleYDepth
      ? {
          text: message("next.coverage.femaleYNote"),
          linkLabel: message("next.coverage.femaleYLearn"),
          href: "/next/learn/sequencing#female-y-coverage",
        }
      : undefined
  );

  function boundCoverageCallbacks(boundScopeKey: string, boundSource: string | undefined) {
    const launchPersonId = person?.id;
    const launchPersonName = person?.name;
    return {
      onStarted: (id: string) => calc?.trackSubmitted("qc/coverage", boundScopeKey, id, boundSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!boundSource) return;
        void calc?.launch("qc/coverage", boundScopeKey, boundSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: launchPersonName ? { surface: "person", people: [launchPersonName] } : { surface: "library" },
        });
      },
    };
  }
</script>

<section class="person-section" id="person-coverage" aria-labelledby="person-coverage-heading">
  <div class="person-section-head">
    <h2 id="person-coverage-heading" tabindex="-1" bind:this={heading}>{message("next.coverage.section")}</h2>
  </div>
  <div class="sheet sheet-pad coverage">
    {#if showSource}
      {#if files.length > 1}
        <div class="coverage-source-row">
          <label class="coverage-source">
            <span>{message("next.coverage.source")}</span>
            <select value={file.id} onchange={(event) => select(event.currentTarget.value)}>
              {#each files as source (source.id)}
                <option value={source.id}>{source.name}</option>
              {/each}
            </select>
          </label>
          {#if linkFile}
            <a class="coverage-file-link" href={fileHref(person, file)}>{message("next.fileDetail.openFile")}</a>
          {/if}
        </div>
      {:else if linkFile}
        <p class="coverage-file">
          <a class="coverage-file-link" href={fileHref(person, file)}>{file.name}</a>
        </p>
      {:else}
        <p class="coverage-file">{file.name}</p>
      {/if}
    {/if}
    <div class="coverage-actions">
      <span>{status}</span>
      {#if canLaunch && file.path}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          data-kind={coverage ? undefined : "primary"}
          disabled={calcState?.busy}
          onclick={() => file.path && void calc?.launch("qc/coverage", scopeKey, file.path)}
        >
          {calcState?.starting
            ? message("next.ui.guided.guidedRun.starting")
            : coverage
              ? message("next.personCalc.recalculate")
              : message("next.data.run.info-calculate-coverage.action")}
        </button>
        <a class="ui-button" data-size="small" href={optionsHref}>
          {message("next.personCalc.options")}
        </a>
      {:else if !remote()}
        <a class="ui-button" data-size="small" data-kind={coverage ? undefined : "primary"} href={optionsHref}>
          {message("next.coverage.detailAction")}
        </a>
      {/if}
      {#if coverage}
        <a class="ui-button" data-kind="primary" data-size="small" href={jobHref(coverage.job_id)}>
          {message("next.coverage.openResult")}
        </a>
      {/if}
    </div>
    {#if calcState && (calcState.starting || calcState.jobId || calcState.error)}
      {@const handlers = boundCoverageCallbacks(scopeKey, file.path)}
      {#key `${person?.id ?? "unassigned"}:qc/coverage:${file.id}:${file.path ?? ""}`}
        <PersonCalcStatus
          op="qc/coverage"
          starting={calcState.starting}
          job={calcState.job}
          jobId={calcState.jobId}
          progress={calcState.progress}
          error={calcState.error}
          optionsHref={remote() ? optionsHref : undefined}
          {api}
          onStarted={handlers.onStarted}
          onRetry={handlers.onRetry}
          onRepairSubmitted={onSubmitted}
        />
      {/key}
    {/if}
    {#if showSize && file.size_gb > 0}<p>{message("next.coverage.size")}: {bytes(file.size_gb * 1e9)}</p>{/if}
    {#if collapseSequencingDetails}
      {@const depth = formatDepth(
        coverage?.mean_depth ?? file.depth,
        coverage ? coverage.depth_method === "sampled_windows" : file.depth_estimated
      )}
      {#if depth}<p>{message("next.coverage.meanDepth")}: {depth}</p>{/if}
    {/if}
    <SequencingDetails
      collapsed={collapseSequencingDetails}
      job={detailsJob}
      {originJob}
      {showSex}
      {showReference}
      summary={coverage}
      depth={file.depth}
      estimated={file.depth_estimated}
      reference={buildReference(file) || undefined}
    />
    {#if coverage?.chromosomes.length}
      {#key file.id}
        <ChromosomeDepth summary={coverage} compact {sexDepthNote} {femaleYNote} />
      {/key}
    {:else}
      <p>{message("next.coverage.measurePrompt")}</p>
    {/if}
  </div>
</section>

<style>
  .coverage {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-width: 0;
  }
  .coverage-source-row,
  .coverage-source,
  .coverage-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .coverage-file-link {
    color: var(--c-primary);
    text-decoration: none;
    overflow-wrap: anywhere;
  }
  .coverage-file-link:hover,
  .coverage-file-link:focus-visible {
    text-decoration: underline;
    text-underline-offset: 0.18em;
  }
  .coverage-source select {
    min-width: 0;
    max-width: 100%;
  }
  .coverage-actions span,
  .coverage-file {
    font-weight: 650;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .coverage-file {
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
</style>
