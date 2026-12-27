<script lang="ts">
  import { Info } from "@lucide/svelte";
  import TermLink from "../learn/TermLink.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import { message } from "../../locale.ts";
  import { ancestryRows, lineageOptions, percent, reportedTree, supportsLineage } from "../../guided/ancestry.ts";
  import { ancestryColour } from "../../guided/ancestry-colours.ts";
  import AncestryBar from "../../guided/AncestryBar.svelte";
  import type { SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import {
    historicYResultNotice,
    sampleSex,
    yDnaEligibility,
    yDnaUnavailable,
    yResultForceNote,
  } from "../../sample-sex.ts";
  import { preferredLineage } from "../../y-result.ts";
  import LineageExternalLinks from "../../components/LineageExternalLinks.svelte";
  import StateSpinner from "../../components/StateSpinner.svelte";
  import YHaplogroup from "../../components/YHaplogroup.svelte";
  import { jobHref } from "../../jobs/format.ts";
  import type { JobsApi, OnlineOnlyApproval } from "../../jobs/api.ts";
  import { text } from "../../strings.ts";
  import { taskHref } from "../../tasks/routes.ts";
  import { lineageEvidence } from "./model.ts";
  import { bestAdmixtureSource, bestLineageSource, type PersonCalcOp } from "./person-calc.ts";
  import type { PersonCalcRunner } from "./person-calc.svelte.ts";
  import PersonCalcStatus from "./PersonCalcStatus.svelte";

  let {
    person,
    sources,
    preferred,
    results,
    loading,
    unavailable,
    retry,
    calc,
    api,
    onSubmitted,
  }: {
    person: Person;
    sources: GenomeFile[];
    preferred?: GenomeFile;
    results: { file: GenomeFile; job: SavedResult }[];
    loading: boolean;
    unavailable: boolean;
    retry: () => void;
    calc?: PersonCalcRunner;
    api?: JobsApi;
    onSubmitted?: (id: string) => void;
  } = $props();
  const { remote } = desktopLocation();
  const proportions = $derived(results.find(({ job }) => job.op === "ancestry/admixture"));
  const rows = $derived(ancestryRows(proportions?.job.result?.metrics ?? {}, 7));
  const ySource = $derived(bestLineageSource(sources, "y", preferred));
  const mtSource = $derived(bestLineageSource(sources, "mt", preferred));
  const lineageSource = $derived(ySource ?? mtSource);
  const yBlocked = $derived(yDnaEligibility("lineage/y", ySource).blocked);
  const femaleForOrder = $derived(Boolean(yBlocked || yDnaUnavailable(sampleSex(person))));
  const orderedLineageOptions = $derived(femaleForOrder ? [...lineageOptions].reverse() : lineageOptions);
  const admixtureSource = $derived(bestAdmixtureSource(sources, preferred));
  const savedOnly = $derived(proportions && !sources.includes(proportions.file));
  const admixtureOptionsHref = $derived(
    admixtureSource ? taskHref("haplogroups", { person, file: proportions?.file ?? admixtureSource }) : undefined
  );
  const proportionsHref = $derived(savedOnly && proportions ? jobHref(proportions.job.id) : admixtureOptionsHref);
  const yState = $derived(calc ? calc.stateFor("lineage/y", person.id, ySource?.path) : undefined);
  const mtState = $derived(calc ? calc.stateFor("lineage/mt", person.id, mtSource?.path) : undefined);
  const admixtureState = $derived(
    calc ? calc.stateFor("ancestry/admixture", person.id, admixtureSource?.path) : undefined
  );
  const canRunAdmixture = $derived(Boolean(calc && !remote() && admixtureSource?.path));
  const loadingLabel = $derived(message("next.ui.routes.personAncestry.looking-for-saved-results"));
  const firstLoadingLineageOp = $derived.by(() => {
    if (!loading) return undefined;
    for (const line of orderedLineageOptions) {
      const entry = preferredLineage(
        results.filter(({ file, job }) => job.op === line.op && file.path && supportsLineage(file.path, line.key)),
        person,
        loading
      );
      const haplogroup = entry?.job.result?.metrics?.haplogroup;
      if (entry && typeof haplogroup === "string" && haplogroup) continue;
      if (line.key === "y" && yBlocked) continue;
      const lineState = line.key === "y" ? yState : mtState;
      if (lineState && (lineState.starting || lineState.jobId)) continue;
      const lineSource = line.key === "y" ? ySource : mtSource;
      if (lineSource) return line.op;
    }
    return undefined;
  });
  const lineageLoading = $derived(firstLoadingLineageOp !== undefined);
  const ancestryLoading = $derived(
    loading && !(proportions && rows.length) && !(admixtureState && (admixtureState.starting || admixtureState.jobId))
  );

  /** Bind callbacks to an immutable snapshot of person + op + source so switching
   *  people or files mid-flight never attributes a receipt or retry to the wrong context. */
  function boundCalcCallbacks(op: PersonCalcOp, sourcePath: string | undefined) {
    const launchPersonId = person.id;
    const launchPersonName = person.name;
    const launchSource = sourcePath;
    return {
      onStarted: (id: string) => calc?.trackSubmitted(op, launchPersonId, id, launchSource),
      onRetry: (onlineOnly?: OnlineOnlyApproval) => {
        if (!launchSource) return;
        void calc?.launch(op, launchPersonId, launchSource, {
          onlineOnly,
          expectedPersonId: launchPersonId,
          origin: { surface: "person", people: [launchPersonName] },
        });
      },
    };
  }
</script>

<section class="summary" aria-label={message("next.ui.routes.personAncestry.ancestry-and-lineage-results")}>
  <div class="summary-head">
    <h2>{message("next.ui.routes.personAncestry.lineage")}</h2>
    {#if lineageSource}<a
        class="ui-button"
        data-size="small"
        href={taskHref("haplogroups", { person, file: lineageSource })}
      >
        {message("next.ui.routes.personAncestry.lineage-details")}
      </a>{/if}
  </div>
  {#if !lineageSource && !results.some(({ job }) => lineageOptions.some(({ op }) => op === job.op))}
    <p class="empty">
      {message("next.ui.routes.personAncestry.no-sequencing-file-is-ready-for")}
    </p>
  {:else}
    <dl class="sheet lineage" aria-busy={lineageLoading || undefined}>
      {#each orderedLineageOptions as line (line.op)}
        {@const entry = preferredLineage(
          results.filter(({ file, job }) => job.op === line.op && file.path && supportsLineage(file.path, line.key)),
          person,
          loading
        )}
        {@const lineSource = line.key === "y" ? ySource : mtSource}
        {@const lineState = line.key === "y" ? yState : mtState}
        {@const lineOptionsHref = lineSource ? taskHref("haplogroups", { person, file: lineSource }) : undefined}
        {@const canRunLine = Boolean(calc && !remote() && lineSource?.path && !(line.key === "y" && yBlocked))}
        {@const haplogroup = entry?.job.result?.metrics?.haplogroup}
        {@const historic = entry && historicYResultNotice(entry.job, person, entry.file)}
        {@const yMuted =
          line.key === "y" && Boolean(yBlocked) && !(entry && typeof haplogroup === "string" && haplogroup)}
        <div class:lineage-muted={yMuted}>
          <dt>
            <span class="line-dot" class:paternal={line.key === "y"}></span><strong>{line.title}</strong>
            {line.description}
          </dt>
          {#if entry && typeof haplogroup === "string" && haplogroup}
            {@const metrics = entry.job.result?.metrics}
            {@const evidence = [
              reportedTree(entry.job.result?.details),
              ...lineageEvidence(metrics, line.key === "mt" ? line.score : undefined),
            ]
              .filter(Boolean)
              .join(" · ")}
            <dd>
              {#if line.key === "y"}<YHaplogroup
                  value={haplogroup}
                  note={yResultForceNote(entry.job)}
                  {metrics}
                  mode="compact"
                />
              {:else}<strong class="lineage-mt">{haplogroup}</strong>{/if}
              {#if historic}
                <small>
                  {historic} <a href={jobHref(entry.job.id)}>{text.viewResult}</a>
                </small>
              {/if}
              <LineageExternalLinks op={line.op} {metrics} details={entry.job.result?.details} />
              <details class="summary-details">
                <summary>{text.details}</summary>
                <div class="summary-details-body">
                  <small>
                    {message("next.ui.routes.personAncestry.from")}
                    <a
                      href={sources.includes(entry.file)
                        ? taskHref("haplogroups", { person, file: entry.file })
                        : jobHref(entry.job.id)}
                    >
                      {entry.file.name}
                    </a>
                  </small>
                  {#if evidence}<small>{evidence}</small>{/if}
                </div>
              </details>
              {#if lineState && (lineState.starting || lineState.jobId || lineState.error)}
                {@const handlers = boundCalcCallbacks(line.op, lineSource?.path)}
                {#key `${person.id}:${line.op}:${lineSource?.path ?? ""}`}
                  <PersonCalcStatus
                    op={line.op}
                    repairContext={{ person, file: lineSource }}
                    starting={lineState.starting}
                    job={lineState.job}
                    jobId={lineState.jobId}
                    progress={lineState.progress}
                    error={lineState.error}
                    optionsHref={lineOptionsHref}
                    {api}
                    onStarted={handlers.onStarted}
                    onRetry={handlers.onRetry}
                    onRepairSubmitted={onSubmitted}
                    compact
                  />
                {/key}
              {/if}
            </dd>
          {:else if line.key === "y" && yBlocked}
            <dd class="lineage-na">
              <span>{message("next.ui.routes.personAncestry.y-not-applicable")}</span>
              <details class="summary-details">
                <summary>{text.details}</summary>
                <div class="summary-details-body">
                  <small>{yBlocked}</small>
                </div>
              </details>
            </dd>
          {:else if lineState && (lineState.starting || lineState.jobId)}
            <dd>
              <PersonCalcStatus
                op={line.op}
                repairContext={{ person, file: lineSource }}
                starting={lineState.starting}
                job={lineState.job}
                jobId={lineState.jobId}
                progress={lineState.progress}
                optionsHref={lineOptionsHref}
                compact
              />
            </dd>
          {:else if lineSource}
            {#if loading}
              <dd class="lineage-loading">
                <span class="skeleton-bar skeleton-call" aria-hidden="true"></span>
                <span class="skeleton-pills" aria-hidden="true">
                  <span class="skeleton-pill" style:--pill-w="68px"></span>
                  <span class="skeleton-pill" style:--pill-w="73px"></span>
                  <span class="skeleton-pill" style:--pill-w="80px"></span>
                </span>
                {#if line.op === firstLoadingLineageOp}
                  <span class="loading-caption" role="status">
                    <StateSpinner />
                    <span>{loadingLabel}</span>
                  </span>
                {:else}
                  <span class="skeleton-footer" aria-hidden="true">
                    <span class="skeleton-bar skeleton-detail"></span>
                  </span>
                {/if}
                {#if lineState?.error}
                  {@const handlers = boundCalcCallbacks(line.op, lineSource.path)}
                  {#key `${person.id}:${line.op}:${lineSource.path ?? ""}`}
                    <PersonCalcStatus
                      op={line.op}
                      repairContext={{ person, file: lineSource }}
                      error={lineState.error}
                      optionsHref={lineOptionsHref}
                      {api}
                      onStarted={handlers.onStarted}
                      onRetry={handlers.onRetry}
                      onRepairSubmitted={onSubmitted}
                      compact
                    />
                  {/key}
                {/if}
              </dd>
            {:else}
              <dd class="lineage-empty">
                {message(unavailable ? "next.library.results.unconfirmed" : "next.library.results.none")}
                {#if canRunLine && lineSource.path}
                  <div class="lineage-action">
                    <button
                      type="button"
                      class="ui-button"
                      data-size="small"
                      disabled={lineState?.busy}
                      onclick={() => lineSource.path && void calc?.launch(line.op, person.id, lineSource.path)}
                    >
                      {line.key === "y" ? message("next.personCalc.findY") : message("next.personCalc.findMt")}
                    </button>
                  </div>
                {/if}
                {#if lineState?.error}
                  {@const handlers = boundCalcCallbacks(line.op, lineSource.path)}
                  {#key `${person.id}:${line.op}:${lineSource.path ?? ""}`}
                    <PersonCalcStatus
                      op={line.op}
                      repairContext={{ person, file: lineSource }}
                      error={lineState.error}
                      optionsHref={lineOptionsHref}
                      {api}
                      onStarted={handlers.onStarted}
                      onRetry={handlers.onRetry}
                      onRepairSubmitted={onSubmitted}
                      compact
                    />
                  {/key}
                {/if}
              </dd>
            {/if}
          {:else}
            <dd>{message("next.ui.routes.personAncestry.needs-a-bam-cram-or-vcf")}</dd>
          {/if}
        </div>
      {/each}
    </dl>
  {/if}
  <div class="summary-head">
    <div class="ancestry-heading">
      <h2>{message("next.ui.routes.personAncestry.ancestry-proportions")}</h2>
      {#if proportions && rows.length}
        <span class="ancestry-info">
          <TermLink mode="tooltip" term="admixture">
            <Info size={16} aria-hidden="true" />
            <span class="visually-hidden">{message("next.ui.routes.personAncestry.about-estimates")}</span>
            {#snippet definitionContent()}
              <strong>{message("next.ui.routes.personAncestry.not-an-ethnicity")}</strong>
              {message("next.ui.routes.personAncestry.these-are-shares-of-reference-populations")}
              {proportions.file.name}.
            {/snippet}
          </TermLink>
        </span>
      {/if}
    </div>
    {#if savedOnly && proportions}
      <a class="ui-button" data-size="small" href={jobHref(proportions.job.id)}>
        {message("next.personAncestry.viewResult")}
      </a>
    {:else if canRunAdmixture && admixtureSource?.path}
      <div class="summary-actions">
        <button
          type="button"
          class="ui-button"
          data-size="small"
          data-kind={rows.length ? undefined : "primary"}
          disabled={admixtureState?.busy}
          onclick={() =>
            admixtureSource.path && void calc?.launch("ancestry/admixture", person.id, admixtureSource.path)}
        >
          {admixtureState?.starting
            ? message("next.ui.guided.guidedRun.starting")
            : rows.length
              ? message("next.personCalc.recalculate")
              : message("next.files.estimateProportions")}
        </button>
        {#if admixtureOptionsHref}
          <a
            class="ui-button"
            data-size="small"
            data-kind={rows.length ? "primary" : undefined}
            href={admixtureOptionsHref}
          >
            {rows.length ? message("next.personAncestry.intervalsAndRegions") : message("next.personCalc.options")}
          </a>
        {/if}
      </div>
    {:else if proportionsHref}
      <a class="ui-button" data-size="small" href={proportionsHref}>
        {savedOnly
          ? message("next.personAncestry.viewResult")
          : rows.length
            ? message("next.personAncestry.intervalsAndRegions")
            : message("next.files.estimateProportions")}
      </a>
    {/if}
  </div>
  <div
    class="sheet sheet-pad ancestry-body"
    class:empty={!(proportions && rows.length) &&
      !ancestryLoading &&
      !(admixtureState && (admixtureState.starting || admixtureState.jobId))}
    aria-busy={ancestryLoading || undefined}
  >
    {#if proportions && rows.length}
      <AncestryBar {rows} />
      <ul class="shares" aria-label={message("next.ui.routes.personAncestry.largest-reported-components")}>
        {#each rows.filter(({ share }) => share > 0).slice(0, 4) as row (row.key)}
          <li style:--swatch={ancestryColour(row.key)}>
            <span title={row.label}>{row.label}</span> <strong>{percent.format(row.share)}</strong>
          </li>
        {/each}
      </ul>
    {:else if ancestryLoading}
      <div class="skeleton-ancestry-bar" aria-hidden="true">
        <span style:flex-grow={46}></span>
        <span style:flex-grow={28}></span>
        <span style:flex-grow={16}></span>
        <span style:flex-grow={10}></span>
      </div>
      <div class="skeleton-shares" aria-hidden="true">
        <span class="skeleton-share" style:inline-size="96px"></span>
        <span class="skeleton-share" style:inline-size="116px"></span>
        <span class="skeleton-share" style:inline-size="88px"></span>
        <span class="skeleton-share" style:inline-size="104px"></span>
      </div>
      <div class="loading-caption ancestry-loading-caption" role="status">
        <StateSpinner />
        <span>{loadingLabel}</span>
      </div>
    {:else if !(admixtureState && (admixtureState.starting || admixtureState.jobId))}
      <p>
        {message(unavailable ? "next.library.results.unconfirmed" : "next.library.results.noAncestry")}
      </p>
    {/if}
    {#if admixtureState && (admixtureState.starting || admixtureState.jobId || admixtureState.error)}
      {@const handlers = boundCalcCallbacks("ancestry/admixture", admixtureSource?.path)}
      {#key `${person.id}:ancestry/admixture:${admixtureSource?.path ?? ""}`}
        <PersonCalcStatus
          op="ancestry/admixture"
          repairContext={{ person, file: admixtureSource }}
          starting={admixtureState.starting}
          job={admixtureState.job}
          jobId={admixtureState.jobId}
          progress={admixtureState.progress}
          error={admixtureState.error}
          optionsHref={admixtureOptionsHref}
          {api}
          onStarted={handlers.onStarted}
          onRetry={handlers.onRetry}
          onRepairSubmitted={onSubmitted}
        />
      {/key}
    {/if}
    {#if unavailable}<button type="button" class="quiet" onclick={retry}>
        {message("next.ui.routes.personAncestry.check-saved-results-again")}
      </button>{/if}
  </div>
</section>

<style>
  .summary-head {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin: var(--section-gap) 0 var(--section-heading-gap);
  }
  .ancestry-heading {
    /* #2907 ann-9aeca16a: reserve the info target's height before results arrive. */
    min-block-size: var(--touch-target);
    display: flex;
    align-items: center;
    gap: var(--sp-1);
  }
  .ancestry-info :global(button.term-link) {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-inline-size: var(--touch-target);
    min-block-size: var(--touch-target);
  }
  .summary-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--sp-2);
  }
  .lineage-action {
    margin-block-start: var(--sp-2);
  }
  .ancestry-body {
    display: grid;
    gap: var(--sp-2);
    min-block-size: 112px;
  }
  .ancestry-body.empty {
    align-content: center;
  }
  .ancestry-body > .quiet {
    justify-self: start;
  }
  h2 {
    margin: 0;
  }
  a:not(.ui-button) {
    color: var(--c-primary);
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .empty,
  .empty p,
  dd {
    margin: 0;
  }
  .empty {
    color: var(--c-text-2);
  }
  .lineage {
    margin: 0;
    padding: 14px 16px;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
    gap: 10px 16px;
  }
  .lineage > div {
    container-type: inline-size;
  }
  dt {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0 7px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  dt strong {
    color: var(--c-text);
    font-size: 14px;
  }
  .line-dot {
    inline-size: 10px;
    block-size: 10px;
    border-radius: 2px;
    background: var(--v2-magenta);
  }
  .line-dot.paternal {
    background: var(--v2-cyan);
  }
  dd {
    margin-block-start: 5px;
  }
  dd strong {
    display: block;
    font: 700 24px/1.2 var(--font-mono);
    margin-block: 4px;
  }
  dd small {
    display: block;
    color: var(--c-text-2);
  }
  .lineage-muted dt strong {
    color: var(--c-text-2);
    font-weight: 600;
  }
  .lineage-muted .line-dot {
    opacity: 0.45;
  }
  .lineage-na {
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  .summary-details {
    margin-block-start: var(--sp-1);
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .summary-details > summary {
    cursor: pointer;
    color: var(--c-text-2);
    inline-size: fit-content;
    font-size: var(--fs-xs);
    line-height: 1.3;
  }
  .summary-details > summary:hover {
    color: var(--c-text);
  }
  .summary-details-body {
    margin-block-start: var(--sp-1);
    display: grid;
    gap: 2px;
  }
  .summary-details small {
    display: block;
    font-size: var(--fs-xs);
    line-height: 1.4;
    color: var(--c-text-2);
  }
  .summary-details small strong {
    display: inline;
    font: inherit;
    font-weight: 600;
    color: var(--c-text);
    margin: 0;
  }
  .summary-details a:not(.ui-button) {
    font-size: inherit;
  }
  .shares {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 16px;
    margin: 0 0 4px;
    padding: 0;
    list-style: none;
  }
  .shares li::before {
    content: "";
    display: inline-block;
    vertical-align: baseline;
    width: 9px;
    height: 9px;
    margin-inline-end: 6px;
    border-radius: 2px;
    background-color: var(--swatch);
    outline: 1px solid var(--c-text-3);
    outline-offset: -1px;
  }
  .lineage-loading {
    display: grid;
    gap: var(--sp-1);
  }
  .lineage-empty {
    min-block-size: 79px;
  }
  @container (width < 231px) {
    .lineage-empty {
      min-block-size: 110px;
    }
  }
  .skeleton-bar {
    display: block;
    border-radius: var(--r-xs);
    background: var(--c-surface-3);
  }
  .skeleton-call {
    inline-size: 46%;
    max-inline-size: 160px;
    block-size: 29px;
  }
  .skeleton-pills {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px;
  }
  .skeleton-pill {
    display: block;
    inline-size: var(--pill-w);
    block-size: 26px;
    border-radius: var(--r-pill);
    background: var(--c-surface-3);
  }
  .skeleton-footer {
    display: flex;
    align-items: center;
    min-block-size: 16px;
  }
  .skeleton-detail {
    inline-size: 56px;
    block-size: 10px;
  }
  .loading-caption {
    display: flex;
    align-items: center;
    gap: 6px;
    min-block-size: 16px;
    font-size: var(--fs-xs);
    line-height: 1.3;
    color: var(--c-text-2);
  }
  .ancestry-loading-caption {
    margin-block-start: var(--sp-1);
  }
  .skeleton-ancestry-bar {
    display: flex;
    gap: 2px;
    overflow: hidden;
    border-radius: var(--r-xs);
  }
  .skeleton-ancestry-bar span {
    flex-basis: 0;
    block-size: 18px;
    background: var(--c-surface-3);
  }
  .skeleton-shares {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 16px;
    margin: 0 0 4px;
    min-block-size: 20px;
  }
  .skeleton-share {
    display: block;
    block-size: 12px;
    margin-block: 4px;
    border-radius: var(--r-xs);
    background: var(--c-surface-3);
  }
  @media (min-width: 801px) and (pointer: fine) {
    /* Leave room for three marked links per column beside the desktop task panel. */
    .lineage {
      padding-inline: var(--sp-2);
      column-gap: var(--sp-2);
    }
    /* Match the skeleton's single legend row regardless of desktop font metrics. */
    .shares {
      min-inline-size: 0;
      flex-wrap: nowrap;
    }
    .shares li {
      display: flex;
      align-items: baseline;
      min-inline-size: 0;
    }
    .shares li > span {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      margin-inline-end: 0.25em;
    }
    .shares li::before,
    .shares li > strong {
      flex-shrink: 0;
    }
  }
  @media (max-width: 800px), (pointer: coarse) {
    .skeleton-pill {
      inline-size: calc(var(--pill-w) + 4px);
      min-block-size: var(--touch-target);
      block-size: var(--touch-target);
    }
    .loading-caption,
    .skeleton-footer {
      min-block-size: var(--touch-target);
    }
    .lineage-empty {
      min-block-size: 125px;
    }
    @container (width < 243px) {
      .lineage-empty {
        min-block-size: 174px;
      }
    }
    .ancestry-body {
      container-type: inline-size;
      min-block-size: 140px;
    }
    @media (max-width: 560px) {
      .ancestry-body {
        min-block-size: 164px;
      }
    }
  }
</style>
