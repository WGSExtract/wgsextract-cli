<script lang="ts">
  import {
    BookOpen,
    Database,
    Eye,
    LibraryBig,
    Plus,
    Server,
    Settings,
    SlidersHorizontal,
    Terminal,
  } from "@lucide/svelte";
  import type { Job } from "./jobs/api.ts";
  import type { RailJob } from "./jobs/rail.ts";
  import { initials, type Person } from "./library.ts";
  import logo from "./logo.svg";
  import { formatNumber } from "./locale.ts";
  import { text } from "./strings.ts";
  import { accessText, type DesktopAccessPage } from "./routes/access/text.ts";
  import { jobsText } from "./jobs/text.ts";
  import JobProgress from "./routes/library/JobProgress.svelte";
  import { fileIssue, personHref, personJob } from "./routes/library/model.ts";
  import { settingsText } from "./settings/strings.ts";

  let {
    people,
    route,
    selection,
    settings,
    references,
    tools,
    jobsRoute,
    activeJobs,
    running,
    jobs,
    canAdd,
    learn,
    access,
    onSameRoute,
    batchProgress,
    version,
    updateVersion,
    showAbout,
  }: {
    people: Person[];
    route: string;
    selection: string | null;
    settings: boolean;
    references: boolean;
    tools: boolean;
    jobsRoute: boolean;
    activeJobs: number;
    running?: RailJob;
    jobs: ReadonlyMap<string, Job>;
    canAdd: boolean;
    learn: boolean;
    access: DesktopAccessPage | null;
    onSameRoute?: () => void;
    batchProgress?: { label: string; complete: number; total: number };
    version?: string;
    updateVersion?: string;
    showAbout: () => void;
  } = $props();

  function reopen(event: MouseEvent & { currentTarget: HTMLAnchorElement }) {
    if (
      !onSameRoute ||
      event.defaultPrevented ||
      event.button !== 0 ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      event.shiftKey ||
      event.currentTarget.hash !== location.hash
    )
      return;
    event.preventDefault();
    onSameRoute();
  }
</script>

<nav class="sidebar" aria-label={text.title}>
  <a class="brand" href="#library"><img src={logo} alt="" width="26" height="26" />{text.title}</a>
  {#if version || updateVersion}
    <button
      type="button"
      class="nav app-version"
      class:update={!!updateVersion}
      onclick={showAbout}
      aria-label={updateVersion ? settingsText.updateAvailable(updateVersion) : settingsText.updateOpenAbout}
    >
      {updateVersion ? settingsText.updateAvailable(updateVersion) : version}
    </button>
  {/if}
  <a class="nav" href="#library" aria-current={route === "library" ? "page" : undefined}>
    <LibraryBig size={17} aria-hidden="true" />{text.library}
  </a>
  {#each people as person (person.id)}
    {@const runningForPerson = personJob(person, jobs) || person.files.some((file) => file.status === "being_made")}
    {@const attention = person.files.some(fileIssue)}
    <a
      class="nav person-nav"
      href={personHref(person.id)}
      aria-current={selection === person.id ? "page" : undefined}
      onclick={reopen}
    >
      <span class="avatar" aria-hidden="true">{initials(person.name)}</span>
      <span class="rail-person">
        {person.name}{#if person.relationship}<small>
            {` ${person.relationship}`}
          </small>{:else if person.files.length > 1}<small>{` ${text.fileCount(person.files.length)}`}</small>{/if}
      </span>
      {#if runningForPerson || attention}
        <span class="pip rail-pip" data-status={runningForPerson ? "being_made" : "needs_fix"} aria-hidden="true"
        ></span>
        <span class="visually-hidden"> {runningForPerson ? text.running : text.attention}</span>
      {/if}
    </a>
  {/each}
  {#if canAdd}<a class="nav" href="#add" aria-current={route.startsWith("add") ? "page" : undefined}>
      <Plus size={17} aria-hidden="true" />{text.add}
    </a>{/if}
  <div class="rail-label">{text.onComputer}</div>
  <a class="nav" href="#jobs" aria-current={jobsRoute ? "page" : undefined}>
    <Terminal size={17} aria-hidden="true" />{text.jobs}
    {#if activeJobs > 0}
      <span class="job-count" aria-hidden="true">{formatNumber(activeJobs)}</span>
      <span class="visually-hidden"> {jobsText.countInRail(activeJobs)}</span>
    {/if}
  </a>
  <a class="nav" href="#tools" aria-current={tools ? "page" : undefined}>
    <SlidersHorizontal size={17} aria-hidden="true" />{text.allTools}
  </a>
  <a class="nav" href="#viewer" aria-current={access === "viewer" ? "page" : undefined} onclick={reopen}>
    <Eye size={17} aria-hidden="true" />{accessText.viewer.title}
  </a>
  <a class="nav" href="#references" aria-current={references ? "page" : undefined}>
    <Database size={17} aria-hidden="true" />{text.references}
  </a>
  <div class="rail-bottom">
    {#if batchProgress}
      <a class="batch-live" href="#library">
        <strong>{batchProgress.label}</strong>
        <progress aria-label={batchProgress.label} max={batchProgress.total} value={batchProgress.complete}></progress>
      </a>
    {:else if running}<JobProgress {...running} side />{/if}
    <a class="nav" href="#learn" aria-current={learn ? "page" : undefined}>
      <BookOpen size={17} aria-hidden="true" />{text.learn}
    </a>
    <a class="nav" href="#phone" aria-current={access === "phone" ? "page" : undefined}>
      <Server size={17} aria-hidden="true" />{accessText.phone.title}
    </a>
    <a class="nav" href="#settings" aria-current={settings ? "page" : undefined}>
      <Settings size={17} aria-hidden="true" />{text.settings}
    </a>
  </div>
</nav>

<style>
  .app-version {
    min-height: auto;
    margin: 0 0 8px;
    font-size: var(--fs-xs);
  }
  .app-version.update {
    color: var(--v2-side-on);
    text-decoration: underline;
  }
  .batch-live {
    display: grid;
    gap: 6px;
    padding: 10px;
    margin-block-end: 6px;
    border: 1px solid var(--v2-side-line);
    border-radius: 9px;
    color: var(--v2-side-strong);
    text-decoration: none;
    font-size: 13px;
  }
  .batch-live:hover {
    background: var(--v2-side-hover);
    text-decoration: underline;
  }
  .batch-live progress {
    margin: 0;
    background: var(--v2-side-on);
  }
  .batch-live progress::-webkit-progress-bar {
    background: var(--v2-side-on);
  }
</style>
