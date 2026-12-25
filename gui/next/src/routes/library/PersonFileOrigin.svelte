<script lang="ts">
  import { desktopLocation } from "../../desktop-location.ts";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { jobHref } from "../../jobs/format.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { formatNumber, message } from "../../locale.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import {
    canInspectFile,
    formatLabValue,
    formatReadLayout,
    inspectOpForFile,
    pickBestOriginResult,
    type FileOriginOp,
  } from "./file-origin.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";

  let {
    sequencingInCoverage = false,
    files,
    file,
    labels,
    person,
    select,
    results = [],
    loading = false,
    installed = false,
    showSource = true,
    calc,
    api,
    onSubmitted,
  }: {
    sequencingInCoverage?: boolean;
    files: GenomeFile[];
    file: GenomeFile;
    labels?: ReadonlyMap<string, string>;
    person?: Person;
    select: (id: string) => void;
    results?: SavedResult[];
    loading?: boolean;
    installed?: boolean;
    showSource?: boolean;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
  } = $props();

  const { remote } = desktopLocation();
  const inspectOp = $derived(inspectOpForFile(file));
  const facts = $derived(pickBestOriginResult(results, inspectOp));
  const optionsHref = $derived(
    inspectOp ? toolTaskHref("file-info", { person, file, op: inspectOp }) : toolTaskHref("file-info", { person, file })
  );
  const canLaunch = $derived(Boolean(calc && inspectOp && canInspectFile(file, installed, remote())));
  const scopeKey = $derived(`${person?.id ?? "unassigned"}:${file.id}`);
  const calcState = $derived(calc && inspectOp ? calc.stateFor(inspectOp, scopeKey, file.path) : undefined);

  const statusText = $derived.by(() => {
    if (file.status === "online_only") return message("next.fileOrigin.onlineOnlyStatus");
    if (facts) return message("next.fileOrigin.inspected");
    if (remote()) return message("next.fileOrigin.remoteOnlyStatus");
    if (loading) return message("next.fileOrigin.loading");
    return message("next.fileOrigin.notInspected");
  });

  const factRows = $derived.by(() => {
    if (!facts) return [] as readonly (readonly [string, string])[];
    const rows: [string, string][] = [];
    if (facts.lab) {
      rows.push([message("next.fileOrigin.lab"), formatLabValue(facts.lab, facts.labSource)]);
    }
    if (!sequencingInCoverage && facts.machine) {
      rows.push([message("next.fileOrigin.machine"), facts.machine]);
    }
    if (!sequencingInCoverage && facts.platform) {
      rows.push([message("next.fileOrigin.platform"), facts.platform]);
    }
    if (facts.aligner) {
      rows.push([message("next.fileOrigin.aligner"), facts.aligner]);
    }
    if (facts.caller) {
      rows.push([message("next.fileOrigin.caller"), facts.caller]);
    }
    const readLayout = formatReadLayout(facts);
    if (!sequencingInCoverage && readLayout) {
      rows.push([message("next.fileOrigin.readLayout"), readLayout]);
    }
    if (!sequencingInCoverage && facts.reference) {
      rows.push([message("next.fileOrigin.reference"), facts.reference]);
    }
    if (facts.flowcell) {
      rows.push([message("next.fileOrigin.flowcell"), facts.flowcell]);
    }
    if (facts.runDate) {
      rows.push([message("next.fileOrigin.runDate"), facts.runDate]);
    }
    if (facts.sampleId) {
      rows.push([message("next.fileOrigin.sampleId"), facts.sampleId]);
    } else if (facts.sampleCount !== undefined) {
      rows.push([message("next.fileOrigin.samples"), formatNumber(facts.sampleCount)]);
    }
    return rows;
  });

  function boundInspectCallbacks(op: FileOriginOp, boundScopeKey: string, boundSource: string | undefined) {
    const launchPersonId = person?.id;
    const launchPersonName = person?.name;
    return {
      onStarted: (id: string) => calc?.trackSubmitted(op, boundScopeKey, id, boundSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!boundSource) return;
        void calc?.launch(op, boundScopeKey, boundSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: launchPersonName ? { surface: "person", people: [launchPersonName] } : { surface: "library" },
        });
      },
    };
  }
</script>

<section class="person-section" id="person-file-origin" aria-labelledby="person-file-origin-heading">
  <div class="person-section-head">
    <h2 id="person-file-origin-heading">{message("next.fileOrigin.section")}</h2>
  </div>
  <div class="sheet sheet-pad file-origin">
    {#if showSource}
      {#if files.length > 1}
        <label class="origin-source">
          <span>{message("next.fileOrigin.source")}</span>
          <select value={file.id} onchange={(event) => select(event.currentTarget.value)}>
            {#each files as source (source.id)}
              <option value={source.id}>{labels?.get(source.id) ?? source.name}</option>
            {/each}
          </select>
        </label>
      {:else}
        <p class="origin-file">{labels?.get(file.id) ?? file.name}</p>
      {/if}
    {/if}
    <div class="origin-actions">
      <span>{statusText}</span>
      {#if canLaunch && file.path && inspectOp}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          data-kind={facts ? undefined : "primary"}
          disabled={calcState?.busy}
          onclick={() => file.path && void calc?.launch(inspectOp, scopeKey, file.path)}
        >
          {calcState?.starting
            ? message("next.ui.guided.guidedRun.starting")
            : facts
              ? message("next.fileOrigin.reinspect")
              : message("next.fileOrigin.inspectAction")}
        </button>
        <a class="ui-button" data-size="small" href={optionsHref}>
          {message("next.personCalc.options")}
        </a>
      {:else if !remote() && file.status !== "online_only"}
        <a class="ui-button" data-size="small" href={optionsHref}>
          {message("next.personCalc.options")}
        </a>
      {/if}
      {#if facts}
        <a class="ui-button" data-kind="primary" data-size="small" href={jobHref(facts.jobId)}>
          {message("next.fileOrigin.viewReport")}
        </a>
      {/if}
    </div>
    {#if inspectOp && calcState && (calcState.starting || calcState.jobId || calcState.error)}
      {@const handlers = boundInspectCallbacks(inspectOp, scopeKey, file.path)}
      {#key `${person?.id ?? "unassigned"}:${inspectOp}:${file.id}:${file.path ?? ""}`}
        <PersonCalcStatus
          repairContext={{ person, file: file }}
          op={inspectOp}
          starting={calcState.starting}
          job={calcState.job}
          jobId={calcState.jobId}
          progress={calcState.progress}
          error={calcState.error}
          optionsHref={remote() || file.status === "online_only" ? optionsHref : undefined}
          {api}
          onStarted={handlers.onStarted}
          onRetry={handlers.onRetry}
          onRepairSubmitted={onSubmitted}
        />
      {/key}
    {/if}
    {#if factRows.length}
      <dl class="origin-facts">
        {#each factRows as [label, value] (label)}
          <div>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        {/each}
      </dl>
    {:else if !facts && file.status === "online_only"}
      <p>{message("next.fileOrigin.onlineOnlyPrompt")}</p>
    {:else if !facts && remote()}
      <p>{message("next.fileOrigin.remoteOnlyPrompt")}</p>
    {:else if !facts && !loading}
      <p>{message("next.fileOrigin.inspectPrompt")}</p>
    {/if}
  </div>
</section>

<style>
  .file-origin {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-width: 0;
  }
  .origin-source,
  .origin-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .origin-source select {
    min-width: 0;
    max-width: 100%;
  }
  .origin-actions span,
  .origin-file {
    font-weight: 650;
  }
  p {
    margin: 0;
    font-size: 13px;
    color: var(--c-text-2);
  }
  .origin-file {
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .origin-facts {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    margin: 0;
  }
  .origin-facts > div {
    flex: 1 1 max-content;
    min-inline-size: 0;
    max-inline-size: 100%;
  }
  dt {
    color: var(--c-text-2);
    font-size: 12px;
  }
  dd {
    margin: 2px 0 0;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
  }
</style>
