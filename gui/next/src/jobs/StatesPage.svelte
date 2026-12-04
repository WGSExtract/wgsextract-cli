<script lang="ts">
  import { onMount } from "svelte";
  import { TriangleAlert, WifiOff } from "@lucide/svelte";
  import type { Person } from "../library.ts";
  import { active, type JobStatus } from "./api.ts";
  import { jobPeople, jobTitle, recoveryLink } from "./details.ts";
  import { jobHref, time } from "./format.ts";
  import { resultCounts, stateTime, statesText as text, summarizeStates } from "./states.ts";
  import type { JobsStore } from "./store.svelte.ts";
  import { jobsText, statusLabel } from "./text.ts";

  let { store, people, synthetic }: { store: JobsStore; people: Person[]; synthetic: boolean } = $props();
  let checking = $state(true);
  const rows = $derived(summarizeStates(store.snapshot));
  const owners = $derived(jobPeople(people));
  const groups: { title: string; states: JobStatus[] }[] = [
    { title: text.working, states: ["queued", "running"] },
    { title: text.results, states: ["succeeded", "cancelled"] },
    { title: text.problems, states: ["failed", "interrupted"] },
  ];

  async function refresh() {
    checking = true;
    try { await store.connect(); }
    finally { checking = false; }
  }

  onMount(() => { void refresh(); });
</script>

<div class="jobs-page states-page">
  <header class="heading">
    <div>
      <a class="back" href="#jobs">{jobsText.jobs}</a>
      <h1>{text.title}</h1>
      <p>{synthetic ? text.fixtureIntro : text.intro}</p>
    </div>
  </header>

  <section class="job-section" aria-labelledby="job-list-state">
    <h2 id="job-list-state">{text.connection}</h2>
    {#if checking && !store.updated}
      <div class="job-sheet state-loading" role="status">
        <strong>{jobsText.loading}</strong>
        <span aria-hidden="true"></span>
        <span aria-hidden="true"></span>
      </div>
    {:else if store.disconnected}
      <div class="job-notice" role="status">
        <WifiOff size={17} aria-hidden="true" />
        <div class="job-grow">
          <strong>{store.updated ? jobsText.disconnected : jobsText.unavailable}</strong>
          {#if store.updated}<p>{jobsText.staleAt(time(store.updated))}</p>{/if}
          {#if checking}<p>{text.checking}</p>{/if}
        </div>
        <button type="button" class="job-button" disabled={checking} onclick={refresh}>{jobsText.retry}</button>
      </div>
    {:else}
      <div class="job-sheet state-record">
        <div class="job-grow">
          <strong>{synthetic ? text.fixtureReady : text.ready}</strong>
          <p class="job-muted">{text.count(store.snapshot.length)}{#if checking} · {text.checking}{/if}</p>
        </div>
        <button type="button" class="job-button" disabled={checking} onclick={refresh}>{text.refresh}</button>
      </div>
    {/if}
  </section>

  {#if store.updated}
    {#if !store.snapshot.length}
      <div class="job-empty">
        <h2>{store.disconnected ? text.staleEmpty : jobsText.empty}</h2>
        <p>{jobsText.emptyHelp}</p>
      </div>
    {:else}
      {#each groups as group (group.title)}
        <section class="job-section" aria-label={group.title}>
          <h2>{group.title}</h2>
          <div class="job-sheet">
            {#each group.states as status (status)}
              {@const row = rows.get(status)}
              {@const job = row?.latest}
              {@const counts = job && resultCounts(job)}
              {@const title = job && jobTitle(job, owners.get(job.id))}
              {@const recovery = job && recoveryLink(job.error?.code, job.error?.repair_op)}
              {@const problem = status === "failed" || status === "interrupted"}
              <article class="state-record" data-tone={job && problem ? status : undefined}>
                <div class="job-grow">
                  <h3 class="job-status" data-status={status}>
                    {#if job && problem}<TriangleAlert size={15} aria-hidden="true" />
                    {:else if job}<span class="job-dot" aria-hidden="true"></span>{/if}
                    {status === "running" && job?.cancel_requested ? jobsText.stopping : statusLabel[status]}
                  </h3>
                  {#if job && row}
                    <p class="state-details"><strong>{title}</strong> · {text.count(row.count)} · <time datetime={stateTime(job)}>{time(stateTime(job), true)}</time>{#if row.tied > 1} · {text.tied(row.tied)}{/if}</p>
                    {#if problem || job.error?.message || job.error?.code}
                      <p>{job.error?.message ?? text.noDiagnostic} {#if job.error?.code}<code>{job.error.code}</code>{/if}</p>
                    {/if}
                    {#if !active(job)}
                      <p class="job-muted">
                        {#if counts}
                          {jobsText.outputCount(counts.outputs)} · {jobsText.warningCount(counts.warnings)}
                        {:else}{text.resultUnavailable}{/if}
                      </p>
                    {/if}
                  {:else}
                    <p class="job-muted">{text.absent}</p>
                  {/if}
                </div>
                {#if job}
                  <div class="job-row">
                    {#if recovery}<a class="job-button" href={recovery.href}>{recovery.label}</a>{/if}
                    <a class="job-button" href={active(job) ? "#jobs" : jobHref(job.id)}
                      aria-label={active(job) ? text.viewJob(title ?? job.op) : text.viewResult(title ?? job.op)}>
                      {active(job) ? text.jobLink : jobsText.viewResult}
                    </a>
                    {#if problem}<a class="job-button" href="#jobs">{text.jobLink}</a>{/if}
                  </div>
                {/if}
              </article>
            {/each}
          </div>
        </section>
      {/each}
    {/if}
  {/if}

  <section class="job-section job-muted" aria-labelledby="unrecorded-states">
    <h2 id="unrecorded-states">{text.notRecorded}</h2>
    <p>{text.boundaries}</p>
  </section>
</div>

<style>
  .state-record {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 14px;
    padding: 10px 12px;
  }
  .state-record + .state-record { border-top: 1px solid var(--c-border); }
  .state-record[data-tone="failed"] { background: var(--c-danger-soft); }
  .state-record[data-tone="interrupted"] { background: var(--c-warn-soft); }
  .job-sheet { overflow: clip; }
  h3 { margin: 0; font-weight: 650; }
  .state-record p { margin: 4px 0 0; }
  .state-details { font-variant-numeric: tabular-nums; }
  .state-loading { padding: 12px; }
  .state-loading span {
    display: block;
    width: 54%;
    height: 8px;
    margin-top: 10px;
    border-radius: var(--r-pill);
    background: var(--c-surface-3);
  }
  .state-loading span:last-child { width: 34%; }
</style>
