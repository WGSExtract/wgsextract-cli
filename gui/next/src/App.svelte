<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import { Monitor, Plus, Wrench } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import AddGenome from "./AddGenome.svelte";
  import GenomeTable from "./GenomeTable.svelte";
  import DnaTest from "./guided/DnaTest.svelte";
  import type { DnaSubmission } from "./guided/dna-test.ts";
  import { guidedRoute } from "./guided/operations.ts";
  import JobResult from "./jobs/JobResult.svelte";
  import JobsPage from "./jobs/JobsPage.svelte";
  import StatesPage from "./jobs/StatesPage.svelte";
  import { active, createJobsApi } from "./jobs/api.ts";
  import { statesText } from "./jobs/states.ts";
  import { createJobsStore } from "./jobs/store.svelte.ts";
  import { jobsText } from "./jobs/text.ts";
  import { diskSize, readLibrary, watchJob, type Disk, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { text } from "./strings.ts";

  type Theme = "system" | "light" | "dark";
  const demo = import.meta.env.DEV;
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let theme: Theme = $state("system");
  let systemDark = $state(systemTheme.matches);
  let route = $state("library");
  let people: Person[] = $state([]);
  let unassigned: GenomeFile[] = $state([]);
  let disks: Disk[] = $state([]);
  let progress: Record<string, JobUpdate> = $state({});
  let loadState: "loading" | "error" | "ready" = $state("loading");
  let switchError = $state(false);
  let updateError = $state(false);
  let main: HTMLElement;
  const watchers = new SvelteMap<string, () => void>();
  const dnaSubmissions = new SvelteMap<string, DnaSubmission>();
  const dnaSources = new Map<string, string>();
  const scope = new AbortController();
  const selection = $derived(people.find((person) => route === `person/${encodeURIComponent(person.id)}`));
  const guided = $derived(guidedRoute(route));
  const guidedPerson = $derived(people.find((person) => encodeURIComponent(person.id) === guided?.personId));
  const settings = $derived(route === "settings");
  const adding = $derived(__WGSE_LIBRARY_EDITS__ && (route === "add" || route.startsWith("add/")));
  const initialPerson = $derived(people.find((person) => route === `add/${encodeURIComponent(person.id)}`)?.id);
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const needsFix = $derived(files.filter((file) => file.status === "needs_fix").length);
  const jobId = $derived(/^jobs\/([A-Za-z0-9-]+)$/.exec(route)?.[1]);
  const statesRoute = $derived(route === "states");
  const jobsRoute = $derived(route === "jobs" || jobId !== undefined || statesRoute);
  const jobsApi = createJobsApi(demo, localToken);
  const jobs = createJobsStore(jobsApi);
  const activeJobs = $derived(jobs.disconnected ? 0 : [...jobs.jobs.values()].filter(active).length);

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

  function saveTheme() {
    try { localStorage.setItem("wgse-next-theme", theme); } catch { /* In-memory only. */ }
  }

  $effect(() => {
    document.documentElement.dataset.theme = theme === "system" ? (systemDark ? "dark" : "light") : theme;
    document.title = `${guided ? text.dnaTest : settings ? text.settings : statesRoute ? statesText.title : jobsRoute ? text.jobs : adding ? text.add : selection?.name ?? text.library} · ${text.title}`;
  });

  $effect(() => {
    const followJobs = route === "jobs";
    untrack(() => jobs.setTracking(followJobs));
  });

  async function load(showLoading = true) {
    if (showLoading) loadState = "loading";
    try {
      const library = await readLibrary(scope.signal);
      ({ people, unassigned, disks } = library);
      loadState = "ready";
      const jobs = new Set(library.people.flatMap((person) => person.files).concat(library.unassigned)
        .flatMap((file) => file.status === "being_made" && file.job ? [file.job] : []));
      for (const [id, stop] of watchers) {
        if (!jobs.has(id)) { stop(); watchers.delete(id); delete progress[id]; }
      }
      for (const id of jobs) {
        if (!watchers.has(id)) watchers.set(id, watchJob(id, (update) => { progress[id] = update; }, () => void load(false)));
      }
    } catch {
      if (!scope.signal.aborted) loadState = "error";
    }
  }

  async function added(personId: string) {
    const from = route;
    await load(false);
    if (route === from) location.hash = `person/${encodeURIComponent(personId)}`;
  }

  onMount(() => {
    theme = readTheme();
    jobs.start();
    const changeTheme = () => { systemDark = systemTheme.matches; };
    const changeRoute = () => {
      route = location.hash.slice(1) || "library";
      void tick().then(() => main.focus());
    };
    route = location.hash.slice(1) || "library";
    systemTheme.addEventListener("change", changeTheme);
    window.addEventListener("hashchange", changeRoute);
    const updateEvent = "wgsextract-gui-check-for-updates";
    const checkForUpdates = () => {
      const tauri = (window as Window & { __TAURI__?: { core: { invoke: (name: string) => Promise<unknown> } } }).__TAURI__;
      updateError = false;
      // The shell validates the saved network consent before reaching the network.
      void tauri?.core.invoke("gfc_update_check_from_menu").catch(() => { updateError = true; });
    };
    if (!demo) window.addEventListener(updateEvent, checkForUpdates);
    if (demo) void load();
    return () => {
      scope.abort();
      jobs.dispose();
      for (const stop of watchers.values()) stop();
      systemTheme.removeEventListener("change", changeTheme);
      window.removeEventListener("hashchange", changeRoute);
      window.removeEventListener(updateEvent, checkForUpdates);
    };
  });

  async function switchToClassic() {
    switchError = false;
    try {
      const result = await fetch("/api/ui-preference", {
        method: "POST", redirect: "error",
        headers: { "content-type": "application/json", "x-gfc-token": localToken() },
        body: JSON.stringify({ ui: "classic" }),
      });
      if (!result.ok) throw new Error("Could not save setting");
      location.assign("/classic/");
    } catch {
      switchError = true;
    }
  }
</script>

<a class="skip" href="#main" onclick={(event) => { event.preventDefault(); main.focus(); }}>{text.skip}</a>
<div class="app">
  <Sidebar {people} selection={selection?.id ?? null} {settings} {jobsRoute} {activeJobs} />
  <header class="top">
    <span><Monitor size={16} aria-hidden="true" />{demo && !__WGSE_REAL_PREVIEW__ ? text.preview : text.local}</span>
    {#if activeJobs > 0}
      <a class="job-strip" href="#jobs"><span class="job-dot" aria-hidden="true"></span>{jobsText.activeCount(activeJobs)}</a>
    {/if}
    <label>{text.theme}
      <select bind:value={theme} onchange={saveTheme}>
        <option value="system">{text.system}</option><option value="light">{text.light}</option><option value="dark">{text.dark}</option>
      </select>
    </label>
  </header>
  <main id="main" tabindex="-1" bind:this={main}>
    {#if updateError}<p role="alert">{text.updateFailed}</p>{/if}
    {#if jobId}
      <JobResult id={jobId} api={jobsApi} />
    {:else if statesRoute}
      <StatesPage store={jobs} synthetic={demo && !__WGSE_REAL_PREVIEW__} />
    {:else if jobsRoute}
      <JobsPage store={jobs} api={jobsApi} {demo} />
    {:else if guided}
      {#if guided.personId && !guidedPerson}
        <h1>{text.dnaTest}</h1>
        {#if demo && loadState === "loading"}
          <p role="status">{text.loading}</p>
        {:else}
          <p role="status">{text.personUnavailable}</p>
          <a class="back" href="#dna-test">{text.useDifferentFile}</a>
        {/if}
      {:else}
        {#key route}<DnaTest person={guidedPerson} formKey={route} sources={dnaSources} submissions={dnaSubmissions} />{/key}
      {/if}
    {:else if settings}
      <h1>{text.settings}</h1>
      {#if !demo}
        <div class="settings">
          <button type="button" class="primary" onclick={switchToClassic}>{text.classicSetting}</button>
          {#if switchError}<p role="alert">{text.switchFailed}</p>{/if}
        </div>
      {:else}
        <p>{text.demoSettings}</p>
      {/if}
    {:else if adding && loadState === "ready"}
      {#key route}
        <AddGenome {people} {initialPerson} {added} />
      {/key}
    {:else}
      <div class="heading">
        <div>
          {#if selection}<a class="back" href="#library">{text.allPeople}</a>{/if}
          <h1>{selection?.name ?? text.library}</h1>
          <a class="back" href={selection ? `#dna-test/${encodeURIComponent(selection.id)}` : "#dna-test"}>{text.dnaTest}</a>
          {#if demo && loadState === "ready"}
            <p>{selection ? (selection.note ?? "") : `${text.counts(people.length, files.length)} ${text.libraryHelp}`}</p>
          {/if}
        </div>
        {#if __WGSE_LIBRARY_EDITS__ && loadState === "ready"}
          <a class="primary" href={selection ? `#add/${encodeURIComponent(selection.id)}` : "#add"}><Plus size={16} aria-hidden="true" />{text.add}</a>
        {:else if demo && !__WGSE_LIBRARY_EDITS__}
          <button class="primary" type="button" disabled title={text.addLater}><Plus size={16} aria-hidden="true" />{text.add}</button>
        {/if}
      </div>
      {#if !demo}
        <p>{text.installed}</p><a class="primary classic" href="/classic/">{text.classic}</a>
      {:else if loadState === "loading"}
        <p role="status">{text.loading}</p>
      {:else if loadState === "error"}
        <p role="alert">{text.failed}</p><button type="button" onclick={() => load()}>{text.retry}</button>
      {:else if route.startsWith("person/") && !selection}
        <p>{text.personUnavailable}</p><a class="back" href="#library">{text.allPeople}</a>
      {:else if files.length === 0}
        <p>{text.noLibrary}</p>
      {:else}
        {#if needsFix && !selection}
          <aside class="notice">
            <Wrench size={17} aria-hidden="true" />
            <div><strong>{text.reviewCount(needsFix)}</strong><span>{text.needsReview}</span></div>
          </aside>
        {/if}
        <GenomeTable people={selection ? [selection] : people} unassigned={selection ? [] : unassigned} {progress} />
        {#if !selection && disks.length}
          <p class="disk-note">{disks.map((disk) => text.freeOn(diskSize(disk.free_gb), disk.name)).join(" · ")}</p>
        {/if}
      {/if}
    {/if}
  </main>
</div>
