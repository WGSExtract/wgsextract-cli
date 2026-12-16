<script lang="ts">
  import ChromosomeDepth from "../../coverage/ChromosomeDepth.svelte";
  import CoverageFacts from "../../coverage/CoverageFacts.svelte";
  import { coverageState, measuredChromosomes } from "../../coverage/model.ts";
  import { desktopLocation } from "../../desktop-location.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { jobHref, bytes } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { sampleSex } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import { buildReference, toolFileHref } from "./model.ts";
  import { canCalculateCoverage } from "./person-calc.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";

  let {
    files,
    file,
    person,
    select,
    installed = false,
    calc,
    api,
    onSubmitted,
    heading = $bindable(),
  }: {
    files: GenomeFile[];
    file: GenomeFile;
    person: Person;
    select: (id: string) => void;
    installed?: boolean;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
    heading?: HTMLHeadingElement;
  } = $props();
  const { remote } = desktopLocation();
  const coverage = $derived(file.coverage);
  const optionsHref = $derived(toolFileHref("coverage", person, [file]));
  const canLaunch = $derived(Boolean(calc && canCalculateCoverage(file, installed, remote())));
  const scopeKey = $derived(`${person.id}:${file.id}`);
  const calcState = $derived(calc ? calc.stateFor("info/calculate-coverage", scopeKey, file.path) : undefined);
  const status = $derived(
    coverage
      ? message(coverage.sampled ? "next.coverage.sampled" : "next.coverage.measured")
      : coverageState(file.depth, file.depth_estimated)
  );
  const evidence = $derived(file.sex_evidence ?? sampleSex(person));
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
    const launchPersonId = person.id;
    const launchPersonName = person.name;
    return {
      onStarted: (id: string) => calc?.trackSubmitted("info/calculate-coverage", boundScopeKey, id, boundSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!boundSource) return;
        void calc?.launch("info/calculate-coverage", boundScopeKey, boundSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: { surface: "person", people: [launchPersonName] },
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
    {#if files.length > 1}
      <label class="coverage-source">
        <span>{message("next.coverage.source")}</span>
        <select value={file.id} onchange={(event) => select(event.currentTarget.value)}>
          {#each files as source (source.id)}
            <option value={source.id}>{source.name}</option>
          {/each}
        </select>
      </label>
    {:else}
      <p class="coverage-file">{file.name}</p>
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
          onclick={() => file.path && void calc?.launch("info/calculate-coverage", scopeKey, file.path)}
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
      {:else}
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
      {#key `${person.id}:info/calculate-coverage:${file.id}:${file.path ?? ""}`}
        <PersonCalcStatus
          op="info/calculate-coverage"
          starting={calcState.starting}
          job={calcState.job}
          jobId={calcState.jobId}
          progress={calcState.progress}
          error={calcState.error}
          {optionsHref}
          {api}
          onStarted={handlers.onStarted}
          onRetry={handlers.onRetry}
          onRepairSubmitted={onSubmitted}
        />
      {/key}
    {/if}
    <CoverageFacts
      summary={coverage}
      depth={file.depth}
      estimated={file.depth_estimated}
      reference={buildReference(file) || text.referenceUnknown}
      size={bytes(file.size_gb * 1e9)}
      alignment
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
  .coverage-source,
  .coverage-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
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
