<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { Ellipsis, FolderOpen, Monitor, Plus, Wrench } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import AddGenome from "./AddGenome.svelte";
  import GenomeTable from "./GenomeTable.svelte";
  import Convert from "./guided/Convert.svelte";
  import { isActive, watchConversion, type ConvertSubmission, type JobStatus } from "./guided/convert-jobs.ts";
  import type { FollowUp } from "./guided/verification.ts";
  import Ancestry from "./guided/Ancestry.svelte";
  import type { AncestryRun } from "./guided/ancestry-jobs.ts";
  import References from "./references/References.svelte";
  import { referenceText } from "./references/strings.ts";
  import JobResult from "./jobs/JobResult.svelte";
  import JobsPage from "./jobs/JobsPage.svelte";
  import StatesPage from "./jobs/StatesPage.svelte";
  import { statesText } from "./jobs/states.ts";
  import { active, createJobsApi, type Job } from "./jobs/api.ts";
  import { createJobsStore } from "./jobs/store.svelte.ts";
  import { jobsText } from "./jobs/text.ts";
  import ToolsPage from "./tools/ToolsPage.svelte";
  import DnaTest from "./guided/DnaTest.svelte";
  import { acceptsDna, dnaSourcePath, type DnaSubmission } from "./guided/dna-test.ts";
  import { guidedRoute, localPath } from "./guided/operations.ts";
  import LibraryDialog from "./LibraryDialog.svelte";
  import { changeVisibility, LibraryError, type LibraryAction } from "./library-edit.ts";
  import { diskSize, readDisks, readLibrary, watchJob, type Disk, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { text } from "./strings.ts";
  import DesktopAccess from "./routes/access/DesktopAccess.svelte";
  import { accessText } from "./routes/access/text.ts";
  import { learnLocation } from "./routes/learn/routes.ts";
  import { text as learnText } from "./routes/learn/text.ts";
  import AboutDialog from "./AboutDialog.svelte";
  import Desktop from "./settings/Desktop.svelte";
  import Setup from "./settings/Setup.svelte";
  import Tools from "./settings/Tools.svelte";
  import { desktop, desktopToken, type DesktopSettings, type Theme } from "./settings/api.ts";
  import { settingsText } from "./settings/strings.ts";
  import "./settings/utility.css";

  const installed = Boolean(desktopToken());
  const demo = import.meta.env.DEV && !installed;
  const libraryEdits = installed || (demo && __WGSE_LIBRARY_EDITS__);
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let theme: Theme = $state("system");
  let themeChosen = false;
  let aboutOpen = $state(false);
  let systemDark = $state(systemTheme.matches);
  let route = $state(location.hash.slice(1) || "library");
  let learnTraversal = $state(false);
  let people: Person[] = $state([]);
  let unassigned: GenomeFile[] = $state([]);
  let unlisted: GenomeFile[] = $state([]);
  let version = $state<string>();
  let loadId = 0;
  let editor = $state<{ action: LibraryAction; version: string }>();
  let feedback = $state("");
  let undo = $state<{ fileId: string; version: string }>();
  let undoBusy = $state(false);
  let undoError = $state("");
  let disks: Disk[] = $state([]);
  let disksStale = $state(false);
  let progress: Record<string, JobUpdate> = $state({});
  let loadState: "loading" | "error" | "unavailable" | "ready" = $state("loading");
  let desktopSettings = $state<DesktopSettings>();
  let desktopError = $state(false);
  let updateError = $state(false);
  let main: HTMLElement;
  const watchers = new SvelteMap<string, () => void>();
  const dnaSubmissions = new SvelteMap<string, DnaSubmission>();
  const dnaSources = new SvelteMap<string, string>();

  function prepareNewExport(job: Job, source?: string, person?: Person) {
    if (!source || !localPath(source) || !acceptsDna(source)) return;
    if (person && !person.files.some((file) => dnaSourcePath(file) === source && file.status === "ready")) return;
    dnaSources.set(person ? `dna-test/${encodeURIComponent(person.id)}` : "dna-test", source);
    const previous = dnaSubmissions.get(source);
    if (previous?.state === "submitted" && previous.id === job.id && !active(job)) dnaSubmissions.delete(source);
  }
  const scope = new AbortController();
  const selection = $derived(people.find((person) => route === `person/${encodeURIComponent(person.id)}`));
  const access = $derived(route === "viewer" || route === "phone" ? route : null);
  const learn = $derived(learnLocation(route));
  const learning = $derived(learn !== null);
  const learnModule = $derived(learning ? import("./routes/learn/LearnPage.svelte") : null);
  const examples = $derived(route === "references/examples");
  const references = $derived(examples || route.split("?")[0] === "references");
  const requestedReference = $derived(new URLSearchParams(route.split("?")[1]).get("genome"));
  const tools = $derived(route === "tools" || route.startsWith("tools/"));
  const guided = $derived(guidedRoute(route));
  const guidedPerson = $derived(people.find((person) => encodeURIComponent(person.id) === guided?.personId));
  const settings = $derived(["settings", "setup", "install"].includes(route));
  const canEdit = $derived.by(() => libraryEdits && loadState === "ready" && Boolean(version));
  const adding = $derived(libraryEdits && (route === "add" || route.startsWith("add/")));
  const initialPerson = $derived(people.find((person) => route === `add/${encodeURIComponent(person.id)}`)?.id);
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const fileNames = $derived(new Map(files.map((file) => [file.id, file.name])));
  const needsFix = $derived(files.filter((file) => file.status === "needs_fix").length);
  const convert = $derived(/^convert(?:\/([^/]+))?$/.exec(route));
  const convertPerson = $derived(people.find((person) => encodeURIComponent(person.id) === convert?.[1]));
  const conversions = new SvelteMap<string, ConvertSubmission>();
  const conversionFollowUps = new SvelteMap<string, FollowUp>();
  const conversionWatchers = new SvelteMap<string, () => void>();
  const refreshedFor = new SvelteSet<string>();

  function refreshAfterConversion(id: string) {
    if (scope.signal.aborted || refreshedFor.has(id)) return;
    refreshedFor.add(id);
    void load(false);
  }

  function trackConversion(key: string, id: string, status?: JobStatus) {
    if (scope.signal.aborted) return;
    conversionWatchers.get(key)?.();
    conversionWatchers.delete(key);
    conversions.set(key, { state: "submitted", id, status });
    if (status === "succeeded") refreshAfterConversion(id);
    if (!isActive(status)) return;
    conversionWatchers.set(key, watchConversion(id, (next) => {
      conversions.set(key, { state: "submitted", id, status: next });
      if (!isActive(next)) conversionWatchers.delete(key);
      if (next === "succeeded") refreshAfterConversion(id);
    }, (missing) => {
      const submission = conversions.get(key);
      if (submission?.state === "submitted" && submission.id === id) {
        conversions.set(key, { ...submission, statusUnavailable: true });
      }
      if (missing) conversionWatchers.delete(key);
    }, true));
  }

  const ancestry = $derived(/^ancestry(?:\/([^/]+))?$/.exec(route));
  const ancestryPerson = $derived(people.find((person) => encodeURIComponent(person.id) === ancestry?.[1]));
  const ancestryRuns = new SvelteMap<string, AncestryRun>();
  const jobId = $derived(/^jobs\/([A-Za-z0-9-]+)$/.exec(route)?.[1]);
  const statesRoute = $derived(route === "states");
  const jobsRoute = $derived(route === "jobs" || jobId !== undefined || statesRoute);
  const jobsApi = createJobsApi(demo, localToken);
  const jobs = createJobsStore(jobsApi);
  const activeJobs = $derived(jobs.disconnected ? 0 : [...jobs.jobs.values()].filter(active).length);
  const referenceRevision = $derived(jobs.snapshot.filter((job) => job.status === "succeeded" &&
    ["ref/library", "ref/index", "ref/verify", "ref/library-delete"].includes(job.op)).map((job) => job.id).sort().join(","));
  const referenceDownloadsActive = $derived(jobs.snapshot.some((job) => job.op === "ref/library" && active(job)));
  const exampleRevision = $derived(jobs.snapshot.filter((job) => job.status === "succeeded" &&
    job.op === "example-genome/download").map((job) => job.id).sort().join(","));

  function localToken() {
    return (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
      ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
  }

  function readTheme(): Theme {
    try {
      const saved = localStorage.getItem("wgse-next-theme");
      if (saved === "system" || saved === "light" || saved === "dark") return saved;
    } catch { /* The system setting works even with storage disabled. */ }
    return "system";
  }

  function saveTheme(next: Theme) {
    theme = next;
    themeChosen = true;
    try { localStorage.setItem("wgse-next-theme", next); } catch { /* In-memory only. */ }
    // The desktop server picks a new port each launch, so localStorage alone forgets the choice.
    if (!demo) void desktop("state/save", { state: { colorTheme: next } }, scope.signal).catch(() => {});
  }

  $effect(() => {
    document.documentElement.dataset.theme = theme === "system" ? (systemDark ? "dark" : "light") : theme;
    const title = route === "setup" ? settingsText.setup : route === "install" ? settingsText.tools :
      settings ? text.settings : examples ? referenceText.examples : references ? text.references : statesRoute ? statesText.title : jobsRoute ? text.jobs : tools ? text.allTools :
        guided ? text.dnaTest : ancestry ? text.ancestry : learn ? text.learn :
          access ? accessText[access].title : convert ? text.convert : adding ? text.add : selection?.name ?? text.library;
    document.title = `${title} · ${text.title}`;
  });

  $effect(() => {
    const followJobs = route === "jobs";
    untrack(() => jobs.setTracking(followJobs));
  });

  $effect(() => {
    if (!demo && exampleRevision) untrack(() => void load(false));
  });

  async function loadDesktop(initial = false) {
    desktopError = false;
    try {
      desktopSettings = await desktop<DesktopSettings>("next/settings", {}, scope.signal);
      if (initial && !themeChosen && desktopSettings.colorTheme) theme = desktopSettings.colorTheme;
      if (initial && route === "library" && desktopSettings.network.consent === "pending") {
        location.replace("#setup");
      }

    } catch { if (!scope.signal.aborted) desktopError = true; }
  }

  function patchDesktop(patch: Partial<DesktopSettings>) {
    if (desktopSettings) desktopSettings = { ...desktopSettings, ...patch };
  }

  async function load(showLoading = true) {
    const requestId = ++loadId;
    if (showLoading) loadState = "loading";
    try {
      const library = await readLibrary(scope.signal, libraryEdits);
      if (requestId !== loadId) return;
      if (!library) {
        loadState = "unavailable";
        return;
      }
      ({ people, unassigned, unlisted, version, disks } = library);
      disksStale = false;
      loadState = "ready";
      const jobs = new Set(library.people.flatMap((person) => person.files).concat(library.unassigned)
        .flatMap((file) => file.status === "being_made" && file.job ? [file.job] : []));
      for (const [id, stop] of watchers) {
        if (!jobs.has(id)) { stop(); watchers.delete(id); delete progress[id]; }
      }
      for (const id of jobs) {
        if (!watchers.has(id)) watchers.set(id, watchJob(id, (update) => { progress[id] = update; }, () => void load(false)));
      }
      return library;
    } catch {
      if (requestId === loadId && !scope.signal.aborted) loadState = "error";
    }
  }

  function openEditor(action: LibraryAction) {
    if (canEdit && version) editor = { action, version };
  }

  function unlist(file: GenomeFile) {
    openEditor({ kind: "file", file, listed: false });
  }

  function dismissEditor() {
    editor = undefined;
  }

  function refreshLibrary() {
    dismissEditor();
    if (adding) location.hash = "library";
    void load();
  }

  async function edited(message: string, options?: { removed?: boolean; undo?: typeof undo }) {
    dismissEditor();
    undoError = "";
    feedback = message;
    undo = options?.undo;
    if (options?.removed) location.hash = "library";
    await load(false);
    if (options?.removed || options?.undo) main.focus();
  }

  async function undoUnlist() {
    if (!undo || undoBusy) return;
    undoBusy = true;
    undoError = "";
    const { fileId, version: receipt } = undo;
    try {
      await changeVisibility(fileId, true, receipt, scope.signal);
      await edited(text.fileRestored);
      main.focus();
    } catch (reason) {
      if (scope.signal.aborted) return;
      if (reason instanceof LibraryError && reason.code === "library_changed") {
        undo = undefined;
        undoError = text.libraryChanged;
        await load(false);
        main.focus();
      } else {
        undoError = text.libraryEditFailed;
      }
    } finally { undoBusy = false; }
  }

  async function refreshDisks() {
    if (route !== "library" || loadState !== "ready" || document.hidden) return;
    try {
      disks = await readDisks(AbortSignal.any([scope.signal, AbortSignal.timeout(3_000)]));
      disksStale = false;
    } catch {
      if (!scope.signal.aborted) disksStale = true;
    }
  }

  function diskBudget(disk: Disk) {
    if (disk.reserved_gb === null) {
      return disk.known_reserved_gb > 0
        ? text.diskSomeEstimated(diskSize(disk.known_reserved_gb))
        : text.diskBudgetUnknown;
    }
    return disk.reserved_gb > 0 ? text.diskBudget(diskSize(disk.reserved_gb)) : "";
  }

  onMount(() => {
    theme = readTheme();
    const changeTheme = () => { systemDark = systemTheme.matches; };
    let traversedLearnHash: string | undefined;
    const trackTraversal = ({ state }: PopStateEvent) => {
      // A new fragment can also emit popstate, but it does not have a visited entry.
      traversedLearnHash = state?.learnVisit?.hash === location.hash ? location.hash : undefined;
    };
    const changeRoute = () => {
      dismissEditor();
      learnTraversal = traversedLearnHash === location.hash;
      traversedLearnHash = undefined;
      route = location.hash.slice(1) || "library";
      if (!learnLocation(route)) void tick().then(() => { main.focus({ preventScroll: true }); window.scrollTo(0, 0); });
    };
    route = location.hash.slice(1) || "library";
    systemTheme.addEventListener("change", changeTheme);
    window.addEventListener("popstate", trackTraversal);
    window.addEventListener("hashchange", changeRoute);
    const updateEvent = "wgsextract-gui-check-for-updates";
    const checkForUpdates = () => {
      const tauri = (window as Window & { __TAURI__?: { core: { invoke: (name: string) => Promise<unknown> } } }).__TAURI__;
      updateError = false;
      // The shell validates the saved network consent before reaching the network.
      void tauri?.core.invoke("gfc_update_check_from_menu").catch(() => { updateError = true; });
    };
    if (!demo) window.addEventListener(updateEvent, checkForUpdates);
    const aboutEvent = "wgsextract-gui-show-about";
    const showAbout = () => { aboutOpen = true; };
    window.addEventListener(aboutEvent, showAbout);
    // The Library starts the CLI. Passive Jobs snapshots must not race that startup.
    void load().finally(() => {
      if (!scope.signal.aborted) jobs.start();
    });
    if (!demo) void loadDesktop(true);
    const diskTimer = setInterval(() => void refreshDisks(), 5_000);
    return () => {
      clearInterval(diskTimer);
      scope.abort();
      jobs.dispose();
      for (const stop of watchers.values()) stop();
      for (const stop of conversionWatchers.values()) stop();
      systemTheme.removeEventListener("change", changeTheme);
      window.removeEventListener("popstate", trackTraversal);
      window.removeEventListener("hashchange", changeRoute);
      window.removeEventListener(updateEvent, checkForUpdates);
      window.removeEventListener(aboutEvent, showAbout);
    };
  });

</script>

<a class="skip" href="#main" onclick={(event) => { event.preventDefault(); main.focus(); }}>{text.skip}</a>
<div class="app">
  <Sidebar {people} selection={selection?.id ?? null} {settings} {references} {tools} {jobsRoute} {activeJobs} learn={!!learn} {access} />
  <header class="top">
    <span><Monitor size={16} aria-hidden="true" />{demo && !__WGSE_REAL_PREVIEW__ ? text.preview : text.local}</span>
    {#if activeJobs > 0}
      <a class="job-strip" href="#jobs"><span class="job-dot" aria-hidden="true"></span>{jobsText.activeCount(activeJobs)}</a>
    {/if}
    <label>{text.theme}
      <select value={theme} onchange={(event) => saveTheme(event.currentTarget.value as Theme)}>
        <option value="system">{text.system}</option><option value="light">{text.light}</option><option value="dark">{text.dark}</option>
      </select>
    </label>
  </header>
  <main id="main" tabindex="-1" bind:this={main}>
    {#if updateError}<p role="alert">{text.updateFailed}</p>{/if}
    {#if references}
      {#key examples}
        <References {demo} {examples} {people} {unassigned} downloadsActive={referenceDownloadsActive}
          requested={requestedReference} revision={referenceRevision} refreshJobs={() => void jobs.refresh()} />
      {/key}
    {:else if jobId}
      {#key jobId}
        <JobResult id={jobId} api={jobsApi} store={jobs} {people} {demo}
          onConversionChanged={refreshAfterConversion} onNewExport={prepareNewExport} />
      {/key}
    {:else if statesRoute}
      <StatesPage store={jobs} {people} synthetic={demo && !__WGSE_REAL_PREVIEW__} />
    {:else if jobsRoute}
      <JobsPage store={jobs} api={jobsApi} {people} {demo} />
    {:else if tools}
      <ToolsPage {route} />
    {:else if guided}
      {#if guided.personId && !guidedPerson}
        <h1>{text.dnaTest}</h1>
        {#if loadState === "loading"}
          <p role="status">{text.loading}</p>
        {:else}
          <p role="status">{text.personUnavailable}</p>
          <a class="back" href="#dna-test">{text.useDifferentFile}</a>
        {/if}
      {:else}
        {#key route}
          <DnaTest person={guidedPerson} formKey={route} sources={dnaSources} submissions={dnaSubmissions} api={jobsApi} {demo} />
        {/key}
      {/if}
    {:else if convert}
      {#if convert[1] && !convertPerson}
        <h1>{text.convert}</h1>
        {#if loadState === "loading"}
          <p role="status">{text.loading}</p>
        {:else}
          <p role="status">{text.personUnavailable}</p>
          <a class="back" href="#convert">{text.useDifferentFile}</a>
        {/if}
      {:else}
        {#key route}
          <Convert person={convertPerson} submissions={conversions} followUps={conversionFollowUps} {trackConversion} />
        {/key}
      {/if}
    {:else if access}
      <DesktopAccess page={access} {demo} />
    {:else if learn && learnModule}
      {#await learnModule}
        <p role="status">{learnText.loading}</p>
      {:then { default: LearnPage }}
        <LearnPage {...learn} restoreScroll={learnTraversal} />
      {:catch}
        <p role="alert">{learnText.loadFailed}</p>
      {/await}
    {:else if ancestry}
      {#if ancestry[1] && !ancestryPerson}
        <h1>{text.ancestry}</h1>
        {#if loadState === "loading"}
          <p role="status">{text.loading}</p>
        {:else}
          <p role="status">{text.personUnavailable}</p>
          <a class="back" href="#ancestry">{text.useDifferentFile}</a>
        {/if}
      {:else}
        {#key route}<Ancestry person={ancestryPerson} runs={ancestryRuns} />{/key}
      {/if}
    {:else if route === "install"}
      <Tools {demo} docsAllowed={!!desktopSettings && desktopSettings.network.consent !== "pending" && desktopSettings.network.mode !== "off"} />
    {:else if settings}
      {#if demo}
        <h1>{route === "setup" ? settingsText.setup : text.settings}</h1>
        <p>{settingsText.demo}</p>
        <a href="#install">{settingsText.tools}</a>
      {:else if desktopSettings}
        {#if route === "setup"}
            <Setup settings={desktopSettings} changed={patchDesktop} />
        {:else}
            {#key JSON.stringify([desktopSettings.path, desktopSettings.target])}
              <Desktop settings={desktopSettings} changed={patchDesktop} />
            {/key}
        {/if}
      {:else if desktopError}
        <p role="alert">{settingsText.loadError}</p><button type="button" onclick={() => loadDesktop()}>{text.retry}</button>
      {:else}
        <p role="status">{settingsText.loading}</p>
      {/if}
    {:else if adding && version}
      {#key route}
        <AddGenome {people} {initialPerson} {version} {installed} refresh={() => load(false)} />
      {/key}
    {:else}
      <div class="heading">
        <div>
          {#if selection}<a class="back" href="#library">{text.allPeople}</a>{/if}
          <h1>{selection?.name ?? text.library}</h1>
          {#if selection?.folder}
            <p class="person-folder"><FolderOpen size={14} aria-hidden="true" /><span class="visually-hidden">{text.personFolder}</span><code>{selection.location ?? selection.folder}</code></p>
          {/if}
          <a class="back" href={selection ? `#dna-test/${encodeURIComponent(selection.id)}` : "#dna-test"}>{text.dnaTest}</a>
          {#if loadState === "ready"}
            <p>{selection ? (selection.note ?? "") : `${text.counts(people.length, files.length)} ${text.libraryHelp}`}</p>
          {/if}
          {#if selection || !route.startsWith("person/")}
            <a class="back" href={selection ? `#convert/${encodeURIComponent(selection.id)}` : "#convert"}>{text.convert}</a>
          {/if}
          <a class="back" href={selection ? `#ancestry/${encodeURIComponent(selection.id)}` : "#ancestry"}>{text.ancestry}</a>
        </div>
        {#if canEdit}
          <div class="library-actions">
            {#if selection}
              {@const person = selection}
              <button type="button" class="quiet" aria-label={text.editPerson} onclick={() => openEditor({ kind: "person", person })}>
                <Ellipsis size={18} aria-hidden="true" />
              </button>
            {/if}
            <a class="primary" href={selection ? `#add/${encodeURIComponent(selection.id)}` : "#add"}><Plus size={16} aria-hidden="true" />{text.add}</a>
          </div>
        {:else if demo && loadState === "ready"}
          <button class="primary" type="button" disabled title={text.addLater}><Plus size={16} aria-hidden="true" />{text.add}</button>
        {/if}
      </div>
      {#if feedback}
        <div class="library-feedback">
          <span role="status">{feedback}</span>
          {#if undo}<button type="button" class="quiet" disabled={undoBusy} onclick={undoUnlist}>{text.undo}</button>{/if}
          <button type="button" class="quiet" disabled={undoBusy} onclick={() => { feedback = ""; undo = undefined; undoError = ""; main.focus(); }}>{text.dismiss}</button>
        </div>
      {/if}
      {#if undoError}<p class="library-edit-error" role="alert">{undoError}</p>{/if}
      {#if loadState === "loading"}
        <p role="status">{text.loading}</p>
      {:else if loadState === "unavailable"}
        <p>{text.installed}</p>
        {#if !demo}<a class="primary classic" href="/classic/">{text.classic}</a>{/if}
      {:else if loadState === "error"}
        <p role="alert">{text.failed}</p><button type="button" onclick={() => load()}>{text.retry}</button>
        {#if !demo}<a class="primary classic" href="/classic/">{text.classic}</a>{/if}
      {:else if route.startsWith("person/") && !selection}
        <p>{text.personUnavailable}</p><a class="back" href="#library">{text.allPeople}</a>
      {:else}
        {#if needsFix && !selection}
          <aside class="notice">
            <Wrench size={17} aria-hidden="true" />
            <div><strong>{text.reviewCount(needsFix)}</strong><span>{text.needsReview}</span>
              <a href="#references">{referenceText.manage}</a></div>
          </aside>
        {/if}
        {#if selection && !selection.files.length}
          <p>{text.personNoFiles}</p>
        {:else if !people.length && !files.length}
          <p>{text.noLibrary} <a href="#references/examples">{referenceText.examplesLink}</a></p>
        {:else}
          <GenomeTable people={selection ? [selection] : people} unassigned={selection ? [] : unassigned} {fileNames} {progress} unlist={canEdit ? unlist : undefined} />
        {/if}
        {#if canEdit && !selection && unlisted.length}
          <details class="unlisted-files">
            <summary>{text.unlistedFiles} ({unlisted.length})</summary>
            <ul>
              {#each unlisted as file (file.id)}
                <li>
                  <div>
                    <span class="tag">{file.tag}</span> <span class="filename">{file.name}</span>
                    {#if file.location}<div class="library-path">{file.location}</div>{/if}
                  </div>
                  <button type="button" class="quiet" aria-label={text.restoreNamed(file.name, file.location)}
                    onclick={() => openEditor({ kind: "file", file, listed: true })}>{text.restoreFile}</button>
                </li>
              {/each}
            </ul>
          </details>
        {/if}
        {#if editor}
          <LibraryDialog {...editor} cancel={dismissEditor} reload={refreshLibrary} saved={edited} />
        {/if}
      {/if}
      {#if loadState === "ready" && route === "library" && disks.length}
        <ul class="disk-note" aria-label={text.diskSpace}>
          {#each disks as disk (disk.id)}
            {@const budget = diskBudget(disk)}
            <li>{text.freeOn(diskSize(disk.free_gb), disk.name)}{budget ? ` · ${budget}` : ""}</li>
          {/each}
        </ul>
        {#if disksStale}<p class="disk-note">{text.diskEstimateStale}</p>{/if}
      {/if}
    {/if}
  </main>
</div>
{#if aboutOpen}<AboutDialog version={desktopSettings?.appVersion} close={() => { aboutOpen = false; }} />{/if}
