<script lang="ts">
  import { onMount, tick } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import { Monitor, Plus, Wrench } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import GenomeTable from "./GenomeTable.svelte";
  import { diskSize, readLibrary, watchJob, type Disk, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { text } from "./strings.ts";
  import Desktop from "./settings/Desktop.svelte";
  import Setup from "./settings/Setup.svelte";
  import Tools from "./settings/Tools.svelte";
  import { desktop, desktopToken, runSetup, type DesktopSettings } from "./settings/api.ts";
  import { settingsText } from "./settings/strings.ts";
  import "./settings/utility.css";

  type Theme = "system" | "light" | "dark";
  const demo = import.meta.env.DEV && !desktopToken();
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let theme: Theme = $state("system");
  let systemDark = $state(systemTheme.matches);
  let route = $state("library");
  let people: Person[] = $state([]);
  let unassigned: GenomeFile[] = $state([]);
  let disks: Disk[] = $state([]);
  let progress: Record<string, JobUpdate> = $state({});
  let loadState: "loading" | "error" | "ready" = $state("loading");
  let desktopSettings = $state<DesktopSettings>();
  let desktopError = $state(false);
  let installing = $state(false);
  let installError = $state(false);
  let installStep = $state("");
  let updateError = $state(false);
  let main: HTMLElement;
  const watchers = new SvelteMap<string, () => void>();
  const scope = new AbortController();
  const selection = $derived(people.find((person) => route === `person/${encodeURIComponent(person.id)}`));
  const settings = $derived(["settings", "setup", "install"].includes(route));
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const needsFix = $derived(files.filter((file) => file.status === "needs_fix").length);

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
    const title = route === "setup" ? settingsText.setup : route === "install" ? settingsText.tools :
      settings ? text.settings : selection?.name ?? text.library;
    document.title = `${title} · ${text.title}`;
  });

  async function loadDesktop(initial = false) {
    desktopError = false;
    try {
      desktopSettings = await desktop<DesktopSettings>("next/settings", {}, scope.signal);
      if (initial && route === "library" && desktopSettings.network.consent === "pending") {
        location.replace("#setup");
      }

    } catch { if (!scope.signal.aborted) desktopError = true; }
  }

  function patchDesktop(patch: Partial<DesktopSettings>) {
    if (desktopSettings) desktopSettings = { ...desktopSettings, ...patch };
  }

  async function install() {
    if (!desktopSettings || installing) return;
    installing = true;
    installError = false;
    installStep = "";
    try { await runSetup(desktopSettings, (label) => { installStep = label; }, scope.signal); }
    catch { if (!scope.signal.aborted) installError = true; }
    finally {
      if (!scope.signal.aborted) await loadDesktop();
      installing = false;
    }
  }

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
    else void loadDesktop(true);
    return () => {
      scope.abort();
      for (const stop of watchers.values()) stop();
      systemTheme.removeEventListener("change", changeTheme);
      window.removeEventListener("hashchange", changeRoute);
      window.removeEventListener(updateEvent, checkForUpdates);
    };
  });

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
    {#if route === "install"}
      <Tools {demo} docsAllowed={!!desktopSettings && desktopSettings.network.consent !== "pending" && desktopSettings.network.mode !== "off"} />
    {:else if settings}
      {#if demo}
        <h1>{route === "setup" ? settingsText.setup : text.settings}</h1>
        <p>{settingsText.demo}</p>
        <a href="#install">{settingsText.tools}</a>
      {:else if desktopSettings}
        {#if route === "setup"}
            <Setup settings={desktopSettings} changed={patchDesktop} {install} busy={installing} error={installError} step={installStep} />
        {:else}
            {#key JSON.stringify([desktopSettings.path, desktopSettings.target])}
              <Desktop settings={desktopSettings} changed={patchDesktop} {installing} />
            {/key}
        {/if}
      {:else if desktopError}
        <p role="alert">{settingsText.loadError}</p><button type="button" onclick={() => loadDesktop()}>{text.retry}</button>
      {:else}
        <p role="status">{settingsText.loading}</p>
      {/if}
    {:else}
      <div class="heading">
        <div>
          {#if selection}<a class="back" href="#library">{text.allPeople}</a>{/if}
          <h1>{selection?.name ?? text.library}</h1>
          {#if demo && loadState === "ready"}
            <p>{selection ? (selection.note ?? "") : `${text.counts(people.length, files.length)} ${text.libraryHelp}`}</p>
          {/if}
        </div>
        {#if demo}
          <button class="primary" type="button" disabled title={text.addLater}><Plus size={16} aria-hidden="true" />{text.add}</button>
        {/if}
      </div>
      {#if !demo}
        <p>{text.installed}</p>
        {#if installing}<p>{settingsText.classicAfterSetup}</p>{:else}<a class="primary classic" href="/classic/">{text.classic}</a>{/if}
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
