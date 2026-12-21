<script lang="ts">
  import SexValue from "../../components/SexValue.svelte";
  import StateSpinner from "../../components/StateSpinner.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { formatNumber, message } from "../../locale.ts";
  import { extractMicroarrayStatsSummary, latestMicroarrayStatsJob } from "./microarray-stats.ts";
  import { onlineOnlyReason } from "./model.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { canCalculateMicroarrayStats } from "./person-calc.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";

  let {
    files,
    file,
    person,
    select,
    saved = [],
    loading = false,
    installed = false,
    showSource = true,
    calc,
    api,
    onSubmitted,
    heading = $bindable(),
  }: {
    files: GenomeFile[];
    file: GenomeFile;
    person?: Person;
    select: (id: string) => void;
    saved?: { file: GenomeFile; job: SavedResult }[];
    loading?: boolean;
    installed?: boolean;
    showSource?: boolean;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
    heading?: HTMLHeadingElement;
  } = $props();

  const { remote } = desktopLocation();
  const optionsHref = $derived(toolTaskHref("chip-info", { person, file }));
  const canLaunch = $derived(Boolean(calc && canCalculateMicroarrayStats(file, installed, remote())));
  const scopeKey = $derived(`${person?.id ?? "unassigned"}:${file.id}`);
  const calcState = $derived(calc ? calc.stateFor("microarray/identify", scopeKey, file.path) : undefined);
  const onlineOnlyMessage = $derived(onlineOnlyReason([file]));
  const latestJob = $derived(latestMicroarrayStatsJob(file, saved));
  const summary = $derived(latestJob ? extractMicroarrayStatsSummary(latestJob) : undefined);
  const statsLoading = $derived(
    loading && !latestJob && !onlineOnlyMessage && !(calcState && (calcState.starting || calcState.jobId))
  );

  const loadingFacts = $derived.by(() => {
    return [
      { key: "chip", label: message("next.microarrayStats.chip"), skeletonWidth: "160px" },
      { key: "build", label: message("next.microarrayStats.build"), skeletonWidth: "72px" },
      { key: "markers", label: message("next.microarrayStats.markers"), skeletonWidth: "84px" },
      { key: "callRate", label: message("next.microarrayStats.callRate"), skeletonWidth: "56px" },
      { key: "zygosity", label: message("next.microarrayStats.zygosity"), skeletonWidth: "96px" },
      { key: "sex", label: message("next.microarrayStats.sex"), skeletonWidth: "60px" },
    ];
  });

  const facts = $derived.by(() => {
    const items: { key: string; label: string; value: string }[] = [];
    const chip = summary?.chip;
    const build = summary?.build
      ? summary.buildAssumed
        ? message("next.microarrayStats.buildAssumed", { build: summary.build })
        : summary.build
      : undefined;
    if (chip) items.push({ key: "chip", label: message("next.microarrayStats.chip"), value: chip });
    if (build) items.push({ key: "build", label: message("next.microarrayStats.build"), value: build });
    if (summary?.markers !== undefined) {
      items.push({
        key: "markers",
        label: message("next.microarrayStats.markers"),
        value: formatNumber(summary.markers),
      });
    }
    if (summary?.callRate !== undefined) {
      items.push({
        key: "callRate",
        label: message("next.microarrayStats.callRate"),
        value: formatNumber(summary.callRate, { style: "percent", maximumFractionDigits: 1 }),
      });
    }
    if (summary?.zygosity !== undefined) {
      items.push({
        key: "zygosity",
        label: message("next.microarrayStats.zygosity"),
        value: message("next.microarrayStats.zygosityValue", {
          percent: formatNumber(summary.zygosity, { style: "percent", maximumFractionDigits: 1 }),
        }),
      });
    }
    if (summary?.sex) {
      items.push({ key: "sex", label: message("next.microarrayStats.sex"), value: summary.sex });
    }
    return items;
  });

  function boundStatsCallbacks(boundScopeKey: string, boundSource: string | undefined) {
    const launchPersonId = person?.id;
    const launchPersonName = person?.name;
    return {
      onStarted: (id: string) => calc?.trackSubmitted("microarray/identify", boundScopeKey, id, boundSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!boundSource) return;
        void calc?.launch("microarray/identify", boundScopeKey, boundSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: launchPersonName ? { surface: "person", people: [launchPersonName] } : { surface: "library" },
        });
      },
    };
  }
</script>

{#if !remote() || summary || statsLoading}
  <section class="person-section" id="person-microarray-stats" aria-labelledby="person-microarray-stats-heading">
    <div class="person-section-head">
      <h2 id="person-microarray-stats-heading" tabindex="-1" bind:this={heading}>
        {message("next.microarrayStats.section")}
      </h2>
    </div>
    <div class="sheet sheet-pad microarray-stats" class:remote={remote()} aria-busy={statsLoading || undefined}>
      {#if showSource}
        {#if files.length > 1}
          <div class="microarray-stats-source">
            <label for="microarray-stats-file">{message("next.microarrayStats.source")}</label>
            <select id="microarray-stats-file" value={file.id} onchange={(event) => select(event.currentTarget.value)}>
              {#each files as source (source.id)}
                <option value={source.id}>{source.name}</option>
              {/each}
            </select>
          </div>
        {:else}
          <p class="microarray-stats-file">{file.name}</p>
        {/if}
      {/if}
      <div class="microarray-stats-actions">
        {#if canLaunch && file.path}
          <button
            type="button"
            class="ui-button"
            data-size="small"
            data-kind={latestJob ? undefined : "primary"}
            disabled={calcState?.busy}
            onclick={() => file.path && void calc?.launch("microarray/identify", scopeKey, file.path)}
          >
            {latestJob ? message("next.personCalc.recalculate") : message("next.microarrayStats.calculate")}
          </button>
          <a class="ui-button" data-size="small" href={optionsHref}>
            {message("next.personCalc.options")}
          </a>
        {:else if !remote()}
          <a class="ui-button" data-size="small" data-kind={latestJob ? undefined : "primary"} href={optionsHref}>
            {message("next.microarrayStats.optionsAction")}
          </a>
        {/if}
        {#if latestJob}
          <a class="ui-button" data-kind="primary" data-size="small" href={jobHref(latestJob.id)}>
            {summary?.htmlOutput
              ? message("next.microarrayStats.openReport")
              : message("next.microarrayStats.openResult")}
          </a>
        {:else if statsLoading}
          <span class="microarray-stats-loading" role="status">
            <StateSpinner />
            <span>{message("next.fileOrigin.loading")}</span>
          </span>
        {/if}
      </div>
      {#if onlineOnlyMessage}
        <p>{onlineOnlyMessage}</p>
      {/if}
      {#if calcState && (calcState.starting || calcState.jobId || calcState.error)}
        {@const handlers = boundStatsCallbacks(scopeKey, file.path)}
        {#key `${person?.id ?? "unassigned"}:microarray/identify:${file.id}:${file.path ?? ""}`}
          <PersonCalcStatus
            op="microarray/identify"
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
      {#if statsLoading || remote() || facts.length}
        <div class="microarray-stats-values">
          {#if statsLoading || remote()}
            <dl
              class="microarray-stats-facts"
              class:reserved={!statsLoading}
              aria-hidden={!statsLoading ? "true" : undefined}
            >
              {#each loadingFacts as fact (fact.key)}
                <div class:microarray-stats-fact-wide={fact.key === "chip"}>
                  <dt>{fact.label}</dt>
                  <dd>
                    <span class="skeleton-bar" style:inline-size={fact.skeletonWidth} aria-hidden="true"></span>
                  </dd>
                </div>
              {/each}
            </dl>
          {/if}
          {#if !statsLoading && facts.length}
            <dl class="microarray-stats-facts">
              {#each facts as fact (fact.key)}
                <div class:microarray-stats-fact-wide={fact.key === "chip"}>
                  <dt>{fact.label}</dt>
                  <dd>
                    {#if fact.key === "sex"}<SexValue value={fact.value} />{:else}{fact.value}{/if}
                  </dd>
                </div>
              {/each}
            </dl>
          {/if}
        </div>
      {/if}
      {#if !latestJob && !statsLoading && !onlineOnlyMessage && !remote()}
        <p>{message("next.microarrayStats.measurePrompt")}</p>
      {/if}
    </div>
  </section>
{/if}

<style>
  .microarray-stats {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-width: 0;
  }
  .microarray-stats-source,
  .microarray-stats-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .microarray-stats-source select {
    min-width: 0;
    max-width: 100%;
  }
  .microarray-stats-file {
    font-weight: 650;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .microarray-stats-values {
    display: grid;
  }
  .microarray-stats-values > dl {
    grid-area: 1 / 1;
    align-self: start;
  }
  /* Keep the loading grid footprint when remote history has only some measured facts. */
  .reserved {
    visibility: hidden;
  }
  .remote .microarray-stats-actions {
    min-block-size: calc(var(--v2-h) - 6px);
  }
  @media (max-width: 800px), (pointer: coarse) {
    .remote .microarray-stats-actions {
      min-block-size: var(--touch-target);
    }
  }
  .microarray-stats-facts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
    gap: 10px 16px;
    margin: 0;
  }
  .microarray-stats-facts div {
    min-width: 0;
  }
  .microarray-stats-fact-wide {
    grid-column: 1 / -1;
    padding-block-end: 8px;
    border-block-end: 1px solid color-mix(in srgb, var(--c-border) 55%, transparent);
  }
  .microarray-stats-facts dt {
    font-size: 12px;
    color: var(--c-text-2);
  }
  .microarray-stats-facts dd {
    min-block-size: 1lh;
    margin: 2px 0 0;
    font-size: 14px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: var(--c-text);
    overflow-wrap: break-word;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .microarray-stats-loading {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .skeleton-bar {
    display: block;
    block-size: 14px;
    max-inline-size: 100%;
    margin-block: 3px;
    border-radius: var(--r-xs);
    background: var(--c-surface-3);
  }
</style>
