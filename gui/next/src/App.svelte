<script lang="ts">
  import { onMount, tick } from "svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { Monitor, Plus, Wrench } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import GenomeTable from "./GenomeTable.svelte";
  import Convert from "./guided/Convert.svelte";
  import ConvertJob from "./guided/ConvertJob.svelte";
  import { isActive, watchConversion, type ConvertSubmission, type JobStatus } from "./guided/convert-jobs.ts";
  import type { FollowUp } from "./guided/verification.ts";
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
  const scope = new AbortController();
  const selection = $derived(people.find((person) => route === `person/${encodeURIComponent(person.id)}`));
  const settings = $derived(route === "settings");
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const needsFix = $derived(files.filter((file) => file.status === "needs_fix").length);
  const convert = $derived(/^convert(?:\/([^/]+))?$/.exec(route));
  const convertPerson = $derived(people.find((person) => encodeURIComponent(person.id) === convert?.[1]));
  const conversions = new SvelteMap<string, ConvertSubmission>();
  const conversionFollowUps = new SvelteMap<string, FollowUp>();
  const conversionWatchers = new SvelteMap<string, () => void>();
  const conversionJob = $derived(/^jobs\/([A-Za-z0-9-]+)$/.exec(route)?.[1]);
  const refreshedFor = new SvelteSet<string>();

  function refreshAfterConversion(id: string) {
    if (!demo || scope.signal.aborted || refreshedFor.has(id)) return;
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
    document.title = `${settings ? text.settings : convert ? text.convert : conversionJob ? text.jobs : selection?.name ?? text.library} · ${text.title}`;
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

  onMount(() => {
    theme = readTheme();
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
      for (const stop of watchers.values()) stop();
      for (const stop of conversionWatchers.values()) stop();
      systemTheme.removeEventListener("change", changeTheme);
      window.removeEventListener("hashchange", changeRoute);
      window.removeEventListener(updateEvent, checkForUpdates);
    };
  });

  async function switchToClassic() {
    switchError = false;
    const token = (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
      ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
    try {
      const result = await fetch("/api/ui-preference", {
        method: "POST", redirect: "error",
        headers: { "content-type": "application/json", "x-gfc-token": token },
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
  <Sidebar {people} selection={selection?.id ?? null} {settings} />
  <header class="top">
    <span><Monitor size={16} aria-hidden="true" />{demo ? text.preview : text.local}</span>
    <label>{text.theme}
      <select bind:value={theme} onchange={saveTheme}>
        <option value="system">{text.system}</option><option value="light">{text.light}</option><option value="dark">{text.dark}</option>
      </select>
    </label>
  </header>
  <main id="main" tabindex="-1" bind:this={main}>
    {#if updateError}<p role="alert">{text.updateFailed}</p>{/if}
    {#if settings}
      <h1>{text.settings}</h1>
      {#if !demo}
        <div class="settings">
          <button type="button" class="primary" onclick={switchToClassic}>{text.classicSetting}</button>
          {#if switchError}<p role="alert">{text.switchFailed}</p>{/if}
        </div>
      {:else}
        <p>{text.demoSettings}</p>
      {/if}
    {:else if convert}
      {#if convert[1] && !convertPerson}
        <h1>{text.convert}</h1>
        {#if demo && loadState === "loading"}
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
    {:else if conversionJob}
      <ConvertJob id={conversionJob} onSuccess={refreshAfterConversion} />
    {:else}
      <div class="heading">
        <div>
          {#if selection}<a class="back" href="#library">{text.allPeople}</a>{/if}
          <h1>{selection?.name ?? text.library}</h1>
          {#if demo && loadState === "ready"}
            <p>{selection ? (selection.note ?? "") : `${text.counts(people.length, files.length)} ${text.libraryHelp}`}</p>
          {/if}
          {#if selection || !route.startsWith("person/")}
            <a class="back" href={selection ? `#convert/${encodeURIComponent(selection.id)}` : "#convert"}>{text.convert}</a>
          {/if}
        </div>
        {#if demo}
          <button class="primary" type="button" disabled title={text.addLater}><Plus size={16} aria-hidden="true" />{text.add}</button>
        {/if}
      </div>
      {#if !demo}
        <p>{text.installed}</p><a class="primary classic" href="/classic/">{text.classic}</a>
      {:else if loadState === "loading"}
        <p role="status">{text.loading}</p>
      {:else if loadState === "error"}
        <p role="alert">{text.failed}</p><button type="button" onclick={() => load()}>{text.retry}</button>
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
