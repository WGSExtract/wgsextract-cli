<script lang="ts">
  import { onMount } from "svelte";
  import { localWorkBusy } from "./settings/local-work.ts";
  import {
    ArrowRightLeft,
    BookOpen,
    Bug,
    CircleArrowUp,
    Database,
    Eye,
    LibraryBig,
    ListTodo,
    LogOut,
    Package,
    Plus,
    Settings,
    SlidersHorizontal,
  } from "@lucide/svelte";
  import Avatar from "./components/Avatar.svelte";
  import { desktopLocation } from "./desktop-location.ts";
  import WgseIcon from "./icons/WgseIcon.svelte";
  import type { Job } from "./jobs/api.ts";
  import type { RailJob } from "./jobs/rail.ts";
  import type { Person } from "./library.ts";
  import logo from "./logo.svg";
  import { formatNumber, message } from "./locale.ts";
  import { text } from "./strings.ts";
  import { accessText, type DesktopAccessPage } from "./routes/access/text.ts";
  import { jobsText } from "./jobs/text.ts";
  import type { ReferenceSection } from "./references/routes.ts";
  import JobProgress from "./routes/library/JobProgress.svelte";
  import { fileIssue, personHref } from "./routes/library/model.ts";
  import { currentPath, onRouteChange } from "./router.ts";
  import { desktopToken, saveUIPreference } from "./settings/api.ts";
  import type { RemoteSignOutControl } from "./settings/remote-access-api.ts";
  import { signInText } from "./settings/remote-access-strings.ts";
  import { settingsText } from "./settings/strings.ts";

  let {
    people,
    route,
    selection,
    settings,
    referenceSection,
    tasks,
    programTools,
    jobsRoute,
    activeJobs,
    attentionJobs,
    running,
    personWork,
    canAdd,
    learn,
    access,
    onSameRoute,
    batchProgress,
    updateVersion,
    showAbout,
    compact = false,
    remote = false,
    disconnected = false,
    remoteSignOut,
  }: {
    people: Person[];
    route: string;
    selection: string | null;
    settings: boolean;
    referenceSection: ReferenceSection | null;
    tasks: boolean;
    programTools: boolean;
    jobsRoute: boolean;
    activeJobs: number;
    attentionJobs: number;
    running?: RailJob;
    personWork: ReadonlyMap<string, Job>;
    canAdd: boolean;
    learn: boolean;
    access: DesktopAccessPage | null;
    onSameRoute?: () => void;
    batchProgress?: { label: string; complete: number; total: number };
    updateVersion?: string;
    showAbout: () => void;
    compact?: boolean;
    remote?: boolean;
    disconnected?: boolean;
    remoteSignOut?: RemoteSignOutControl;
  } = $props();

  const { installed, remote: locationRemote } = desktopLocation();
  const canReportIssue = $derived(installed && !remote && !locationRemote());
  const canSwitchUI = Boolean(desktopToken());
  let switching = $state(false);
  let switchError = $state(false);
  let reportIssueHash = $state(typeof window !== "undefined" && window.location.hash === "#report-issue");

  onMount(() => {
    const syncHash = () => {
      reportIssueHash = window.location.hash === "#report-issue";
    };
    syncHash();
    const stopRoute = onRouteChange(syncHash);
    window.addEventListener("hashchange", syncHash);
    return () => {
      stopRoute();
      window.removeEventListener("hashchange", syncHash);
    };
  });

  async function switchUI() {
    if ($localWorkBusy) return;
    switching = true;
    switchError = false;
    try {
      await saveUIPreference("classic");
    } catch {
      switching = false;
      switchError = true;
      return;
    }
    location.replace("/classic/");
  }

  function reopen(event: MouseEvent & { currentTarget: HTMLAnchorElement }) {
    if (
      !onSameRoute ||
      event.defaultPrevented ||
      event.button !== 0 ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      event.shiftKey ||
      `${event.currentTarget.pathname}${event.currentTarget.search}` !== currentPath()
    )
      return;
    event.preventDefault();
    onSameRoute();
  }
</script>

{#snippet personLinks()}
  {#each people as person (person.id)}
    {@const work = personWork.get(person.id)}
    {@const runningForPerson = work?.status === "running"}
    {@const queued = work?.status === "queued"}
    {@const attention = work?.status === "failed" || work?.status === "interrupted" || person.files.some(fileIssue)}
    <a
      class="nav person-nav"
      href={personHref(person)}
      aria-current={selection === person.id ? "page" : undefined}
      onclick={reopen}
    >
      <Avatar {person} />
      <span class="rail-person">
        {person.name}{#if person.relationship}<small>
            {` ${person.relationship}`}
          </small>{:else if person.files.length > 1}<small>{` ${text.fileCount(person.files.length)}`}</small>{/if}
      </span>
      {#if runningForPerson || attention || queued}
        <span
          class="pip rail-pip"
          data-status={attention ? "needs_fix" : runningForPerson ? "being_made" : "neutral"}
          aria-hidden="true"
        ></span>
        <span class="visually-hidden">
          {[
            runningForPerson ? (work?.cancel_requested ? jobsText.stopping : text.running) : queued ? text.queued : "",
            attention ? text.attention : "",
          ]
            .filter(Boolean)
            .join(" · ")}
        </span>
      {/if}
    </a>
  {/each}
{/snippet}

{#snippet liveWork()}
  {#if batchProgress}
    <a class="batch-live" href="/next/">
      <strong>{batchProgress.label}</strong>
      <progress aria-label={batchProgress.label} max={batchProgress.total} value={batchProgress.complete}></progress>
    </a>
  {:else if running}<JobProgress {...running} side {disconnected} />{/if}
{/snippet}

<nav class="sidebar" aria-label={text.title}>
  <a class="brand" href="/next/"><img src={logo} alt="" width="26" height="26" />{text.title}</a>
  <a class="nav" href="/next/" aria-current={route === "" || route.startsWith("?") ? "page" : undefined}>
    <LibraryBig size={18} aria-hidden="true" />{text.library}
  </a>
  {#if !compact}{@render personLinks()}{/if}
  {#if canAdd}<a class="nav" href="/next/add" aria-current={route.startsWith("add") ? "page" : undefined}>
      <Plus size={18} aria-hidden="true" />{text.add}
    </a>{/if}
  <div class="rail-label">{text.onComputer}</div>
  <a class="nav" href="/next/jobs" aria-current={jobsRoute ? "page" : undefined}>
    <ListTodo size={18} aria-hidden="true" />{text.jobs}
    {#if activeJobs > 0 || attentionJobs > 0}
      <span class="job-indicators" aria-hidden="true">
        {#if activeJobs > 0}
          <span class="job-count" title={jobsText.countInRail(activeJobs)}>{formatNumber(activeJobs)}</span>
        {/if}
        {#if attentionJobs > 0}
          <span
            class="pip rail-pip"
            data-status="needs_fix"
            title={message("next.intake.attentionCount", { count: attentionJobs })}
          ></span>
        {/if}
      </span>
      {#if activeJobs > 0}
        <span class="visually-hidden"> {jobsText.countInRail(activeJobs)}</span>
      {/if}
      {#if attentionJobs > 0}
        <span class="visually-hidden"> {message("next.intake.attentionCount", { count: attentionJobs })}</span>
      {/if}
    {/if}
  </a>
  {#if compact}{@render liveWork()}{/if}
  {#if !remote}
    <a class="nav" href="/next/tasks" aria-current={tasks ? "page" : undefined}>
      <SlidersHorizontal size={18} aria-hidden="true" />{text.allTools}
    </a>
    <a class="nav" href="/next/viewer" aria-current={access === "viewer" ? "page" : undefined} onclick={reopen}>
      <Eye size={18} aria-hidden="true" />{accessText.viewer.title}
    </a>
    <a class="nav" href="/next/references/genomes" aria-current={referenceSection === "genomes" ? "page" : undefined}>
      <WgseIcon name="reference-genome" size={18} aria-hidden="true" />{text.referenceGenomes}
    </a>
    <a
      class="nav"
      href="/next/references/data"
      aria-current={referenceSection === "data" || referenceSection === "examples" ? "page" : undefined}
    >
      <Database size={18} aria-hidden="true" />{text.references}
    </a>
    <a class="nav" href="/next/programs" aria-current={programTools ? "page" : undefined}>
      <Package size={18} aria-hidden="true" />{text.programTools}
    </a>
  {/if}
  <div class="rail-bottom">
    {#if !compact}{@render liveWork()}{/if}
    {#if updateVersion}
      <button type="button" class="nav rail-update" aria-haspopup="dialog" onclick={showAbout}>
        <CircleArrowUp size={18} aria-hidden="true" />{settingsText.updateAvailable(updateVersion)}
      </button>
    {/if}
    <a class="nav" href="/next/learn" aria-current={learn ? "page" : undefined}>
      <BookOpen size={18} aria-hidden="true" />{text.learn}
    </a>
    {#if canReportIssue}
      <a class="nav" href="/next/settings#report-issue" aria-current={settings && reportIssueHash ? "page" : undefined}>
        <Bug size={18} aria-hidden="true" />{text.reportIssue}
      </a>
    {/if}
    <a class="nav" href="/next/settings" aria-current={settings && !reportIssueHash ? "page" : undefined}>
      <Settings size={18} aria-hidden="true" />{text.settings}
    </a>
    {#if remoteSignOut}
      <button
        type="button"
        class="nav rail-button"
        disabled={remoteSignOut.busy}
        onclick={() => remoteSignOut.signOut(false)}
      >
        <LogOut size={18} aria-hidden="true" />{signInText.signOut}
      </button>
      {#if remoteSignOut.error}
        <p class="rail-switch-error" role="alert">{signInText.signOutFailed}</p>
        <button
          type="button"
          class="nav rail-button"
          disabled={remoteSignOut.busy}
          onclick={() => remoteSignOut.signOut(false)}
        >
          {text.retry}
        </button>
      {/if}
    {/if}
    {#if canSwitchUI}
      <button
        type="button"
        class="nav rail-button"
        title={message("app.next.switchHelp")}
        disabled={switching || $localWorkBusy}
        onclick={switchUI}
      >
        <ArrowRightLeft size={18} aria-hidden="true" />{message("next.shell.switchClassic")}
      </button>
      {#if $localWorkBusy}
        <p class="rail-switch-error" role="status">{message("app.next.switchBusy")}</p>
      {:else if switchError}
        <p class="rail-switch-error" role="alert">{message("app.next.switchSaveError")}</p>
        <a class="nav" href="/classic/">{message("app.next.switchOnce")}</a>
      {/if}
    {/if}
  </div>
  {#if compact && people.length}
    <div class="rail-divider"></div>
    {@render personLinks()}
  {/if}
</nav>

<style>
  .rail-update,
  .rail-button {
    width: 100%;
    border: 0;
    background: transparent;
    color: inherit;
    text-align: start;
    overflow-wrap: anywhere;
  }
  .rail-update {
    color: var(--v2-side-strong);
  }
  .rail-button:hover:not(:disabled) {
    background: var(--v2-side-hover);
    color: var(--v2-side-strong);
  }
  .rail-button:disabled {
    opacity: 0.65;
  }
  .rail-switch-error {
    margin: 4px 8px;
    font-size: 13px;
    overflow-wrap: anywhere;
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
