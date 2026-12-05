<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { resolveWorkspaceDisplayPath } from "../../app/shared/workspace-paths.ts";
  import BatchSheet from "./batch/BatchSheet.svelte";
  import { analyses, currentAnalysisSource } from "./batch/analyses.ts";
  import { eligibleItems, type BatchPlan } from "./batch/plan.ts";
  import { createBatchRun } from "./batch/run.svelte.ts";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { Plus } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import AddGenome from "./AddGenome.svelte";
  import Convert from "./guided/Convert.svelte";
  import { isActive, watchConversion, type ConvertSubmission, type JobStatus } from "./guided/convert-jobs.ts";
  import type { FollowUp } from "./guided/verification.ts";
  import Ancestry from "./guided/Ancestry.svelte";
  import type { AncestryRun } from "./guided/ancestry-jobs.ts";
  import { resultRevision } from "./guided/saved-results.svelte.ts";
  import References from "./references/References.svelte";
  import { referenceText } from "./references/strings.ts";
  import JobResult from "./jobs/JobResult.svelte";
  import JobsPage from "./jobs/JobsPage.svelte";
  import StatesPage from "./jobs/StatesPage.svelte";
  import { statesText } from "./jobs/states.ts";
  import { active, createJobsApi, type Job } from "./jobs/api.ts";
  import { createJobsStore } from "./jobs/store.svelte.ts";
  import FixReview from "./routes/library/FixReview.svelte";
  import LibraryPage from "./routes/library/LibraryPage.svelte";
  import PersonPage from "./routes/library/PersonPage.svelte";
  import { repairKey, repairPlan, type QuickFix } from "./routes/library/repair-plan.ts";
  import TopBar from "./components/TopBar.svelte";
  import StateLoading from "./components/StateLoading.svelte";
  import StateNotice from "./components/StateNotice.svelte";
  import ThemeControl from "./components/ThemeControl.svelte";
  import { activeWork } from "./jobs/rail.ts";
  import { genomeGroups, personHref } from "./routes/library/model.ts";
  import ToolsPage from "./tools/ToolsPage.svelte";
  import DnaTest from "./guided/DnaTest.svelte";
  import { acceptsDna, dnaSourcePath, type DnaSubmission } from "./guided/dna-test.ts";
  import { guidedRoute, localPath } from "./guided/operations.ts";
  import LibraryDialog from "./LibraryDialog.svelte";
  import { changeVisibility, LibraryError, type LibraryAction } from "./library-edit.ts";
  import {
    orderPeople,
    readDisks,
    readLibrary,
    watchJob,
    type Disk,
    type GenomeFile,
    type JobUpdate,
    type Person,
  } from "./library.ts";
  import { text } from "./strings.ts";
  import DesktopAccess from "./routes/access/DesktopAccess.svelte";
  import ViewerView from "./routes/access/ViewerView.svelte";
  import type { OpenViewer, ViewerEntry } from "./routes/access/viewer.ts";
  import { accessText } from "./routes/access/text.ts";
  import { learnHref, learnLocation } from "./routes/learn/routes.ts";
  import { learnHistory } from "./routes/learn/history.ts";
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
  let themeWrite = Promise.resolve();
  let aboutOpen = $state(false);
  let systemDark = $state(systemTheme.matches);
  let route = $state(location.hash.slice(1) || "library");
  let learnTraversal = $state(false);
  let people: Person[] = $state([]);
  let unassigned: GenomeFile[] = $state([]);
  let unlisted: GenomeFile[] = $state([]);
  let version = $state<string>();
  let loadId = 0;
  let libraryReadStartedAt: number | undefined;
  let editor = $state<{ action: LibraryAction; version: string }>();
  let fixes = $state<GenomeFile[]>();
  let batchSheet = $state.raw<BatchPlan>();
  let batchOpener: HTMLElement | undefined;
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
  let libraryScroll = 0;
  let viewerEntry = $state.raw<ViewerEntry>();
  let viewerOpener: HTMLElement | undefined;
  let viewerScroll = 0;
  let viewerBack = $state<HTMLButtonElement>();
  let parentLink = $state<HTMLAnchorElement>();
  const watchers = new SvelteMap<string, () => void>();
  const libraryJobWatchers = new SvelteMap<string, () => void>();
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
  const orderedPeople = $derived(orderPeople(people));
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
  const bareSetup = $derived(!viewerEntry && route === "setup");
  const canEdit = $derived.by(() => libraryEdits && loadState === "ready" && Boolean(version));
  const adding = $derived(libraryEdits && (route === "add" || route.startsWith("add/")));
  const initialPerson = $derived(people.find((person) => route === `add/${encodeURIComponent(person.id)}`)?.id);
  const assignFile = $derived(unassigned.find((file) => route === `add/file/${encodeURIComponent(file.id)}`));
  const initialFiles = $derived(
    assignFile
      ? (genomeGroups(unassigned).find(({ files }) => files.includes(assignFile))?.files ?? []).flatMap((file) =>
          file.selection ? [{ ...file.selection, name: file.name, kind: file.tag }] : []
        )
      : []
  );
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const convert = $derived(/^convert(?:\/([^/]+)(?:\/([^/]+))?)?$/.exec(route));
  const convertPerson = $derived(people.find((person) => encodeURIComponent(person.id) === convert?.[1]));
  const convertFile = $derived(convert?.[2]);
  const conversions = new SvelteMap<string, ConvertSubmission>();
  const conversionFollowUps = new SvelteMap<string, FollowUp>();
  const conversionWatchers = new SvelteMap<string, () => void>();
  const refreshedFor = new SvelteSet<string>();

  function refreshLibraryForJobs(ids: string[]) {
    if (scope.signal.aborted) return;
    let changed = false;
    for (const id of ids) {
      if (refreshedFor.has(id)) continue;
      refreshedFor.add(id);
      changed = true;
    }
    if (changed) void load(false);
  }

  function refreshAfterConversion(id: string) {
    refreshLibraryForJobs([id]);
  }

  function trackConversion(key: string, id: string, status?: JobStatus) {
    if (scope.signal.aborted) return;
    conversionWatchers.get(key)?.();
    conversionWatchers.delete(key);
    conversions.set(key, { state: "submitted", id, status });
    if (status === "succeeded") refreshAfterConversion(id);
    if (!isActive(status)) return;
    conversionWatchers.set(
      key,
      watchConversion(
        id,
        (next) => {
          conversions.set(key, { state: "submitted", id, status: next });
          if (!isActive(next)) conversionWatchers.delete(key);
          if (next === "succeeded") refreshAfterConversion(id);
        },
        (missing) => {
          const submission = conversions.get(key);
          if (submission?.state === "submitted" && submission.id === id) {
            conversions.set(key, { ...submission, statusUnavailable: true });
          }
          if (missing) conversionWatchers.delete(key);
        },
        true
      )
    );
  }

  const ancestry = $derived(/^ancestry(?:\/([^/]+)(?:\/([^/]+))?)?$/.exec(route));
  const ancestryPerson = $derived(people.find((person) => encodeURIComponent(person.id) === ancestry?.[1]));
  const ancestryFile = $derived(ancestry?.[2]);
  const ancestryRuns = new SvelteMap<string, AncestryRun>();
  const jobId = $derived(/^jobs\/([A-Za-z0-9-]+)$/.exec(route)?.[1]);
  const statesRoute = $derived(route === "states");
  const jobsRoute = $derived(route === "jobs" || jobId !== undefined || statesRoute);
  const jobsApi = createJobsApi(demo, localToken);
  const jobs = createJobsStore(jobsApi);
  const batch = createBatchRun(
    () => jobs.jobs,
    () => {
      void jobs.refresh();
    },
    (item) => {
      if (!item.resultHref) return files.some((file) => repairKey(file) === item.sourceKey);
      const person = people.find(({ id }) => id === item.person?.id);
      const op = item.eligibility.kind === "eligible" && item.eligibility.op;
      const analysis = analyses.find((recipe) => recipe.op === op);
      return !!(person && analysis && currentAnalysisSource(analysis, person, item));
    },
    (id) => jobsApi.cancel(id)
  );
  const repairFailures = new SvelteMap<string, string>();
  const repairFailure = (file: GenomeFile) => repairFailures.get(repairKey(file));
  const libraryRepairs = $derived(
    repairPlan(orderedPeople, unassigned, (file) =>
      batch.isReserved(file.id)
        ? "An earlier index submission is still being checked. See Batch results."
        : repairFailure(file)
    )
  );
  $effect(() => {
    const outcomes = batch.outcomes;
    untrack(() => {
      for (const { item, state, reason } of outcomes) {
        if (!item.resultHref && state === "failed" && reason) repairFailures.set(item.sourceKey, reason);
      }
    });
  });
  const quickFix = $derived<QuickFix | undefined>(
    installed && canEdit
      ? {
          busy: batch.busy,
          count: (person) =>
            eligibleItems(libraryRepairs).filter((item) => person === undefined || item.person?.id === person).length,
          open: (opener: HTMLElement, person?: string) => {
            if (batch.busy || batchSheet) return;
            batchOpener = opener;
            batchSheet = {
              ...libraryRepairs,
              items: libraryRepairs.items.filter((item) => person === undefined || item.person?.id === person),
            };
          },
        }
      : undefined
  );

  async function closeBatchSheet() {
    const opener = batchOpener;
    batchOpener = undefined;
    batchSheet = undefined;
    await tick();
    if (!batchSheet)
      (opener?.isConnected && !opener.matches(":disabled") ? opener : main).focus({ preventScroll: true });
  }
  function confirmAnalysis(plan: BatchPlan, opener: HTMLElement) {
    if (batch.busy) return;
    batchOpener = opener;
    batchSheet = plan;
  }
  const historyRevision = $derived(resultRevision(jobs.snapshot));
  const rail = $derived(activeWork(jobs.disconnected ? [] : jobs.jobs.values(), people));
  const pageWidth = $derived(
    viewerEntry || access === "viewer"
      ? "wide"
      : settings || jobsRoute || adding || guided || convert || access === "phone"
        ? "narrow"
        : "standard"
  );
  const back = $derived.by(() => {
    if (viewerEntry) {
      const t = accessText.viewer;
      return {
        label: selection ? t.backTo(selection.name) : viewerEntry.source === "result" ? t.backToResult : t.back,
        href: "",
      };
    }
    if (jobId) return { label: text.jobs, href: "#jobs" };
    if (statesRoute || route === "install") return { label: text.settings, href: "#settings" };
    if (learn && learn.page !== "index") return { label: text.learn, href: learnHref() };
    const parent = adding
      ? people.find((person) => person.id === initialPerson)
      : (guidedPerson ?? convertPerson ?? ancestryPerson);
    if (parent) return { label: parent.name, href: personHref(parent.id) };
    if (route.startsWith("person/") || adding) return { label: text.library, href: "#library" };
  });
  const referenceRevision = $derived(
    jobs.snapshot
      .filter(
        (job) =>
          job.status === "succeeded" &&
          ["ref/library", "ref/index", "ref/verify", "ref/library-delete"].includes(job.op)
      )
      .map((job) => job.id)
      .sort()
      .join(",")
  );
  const referenceDownloadsActive = $derived(jobs.snapshot.some((job) => job.op === "ref/library" && active(job)));
  const activeRealigns = $derived(
    jobs.disconnected
      ? ""
      : jobs.snapshot
          .filter((job) => job.op === "realign" && active(job))
          .map(({ id, status }) => `${id}:${status}`)
          .sort()
          .join(",")
  );
  const listedSuccesses = new SvelteSet<string>();
  let sawJobSnapshot = false;
  let observedRealigns = "";

  $effect(() => {
    if (!installed || loadState !== "ready" || activeRealigns === observedRealigns) return;
    observedRealigns = activeRealigns;
    if (activeRealigns)
      untrack(() => {
        void load(false);
      });
  });

  $effect(() => {
    if (jobs.updated === undefined) return;
    const succeeded = [...jobs.jobs.values()].filter((job) => job.status === "succeeded");
    untrack(() => {
      const newSuccesses = succeeded.filter(({ id }) => !listedSuccesses.has(id));
      for (const { id } of newSuccesses) listedSuccesses.add(id);
      // The server timestamps completions to the second. Include the read's
      // second so a completion in that same second isn't lost at startup.
      const cutoff = libraryReadStartedAt === undefined ? undefined : Math.floor(libraryReadStartedAt / 1000) * 1000;
      const needsRefresh = sawJobSnapshot
        ? newSuccesses
        : newSuccesses.filter(
            ({ id, finished }) =>
              libraryJobWatchers.has(id) || (cutoff !== undefined && finished && Date.parse(finished) >= cutoff)
          );
      refreshLibraryForJobs(needsRefresh.map(({ id }) => id));
      sawJobSnapshot = true;
    });
  });

  function review(files: GenomeFile[]) {
    fixes = files;
  }

  const openViewer: OpenViewer = (entry, opener) => {
    if (!installed || viewerEntry) return;
    viewerScroll = main.scrollTop;
    viewerOpener = opener;
    viewerEntry = entry;
    void tick().then(() => {
      main.scrollTop = 0;
      viewerBack?.focus({ preventScroll: true });
    });
  };

  async function returnFromViewer() {
    const opener = viewerOpener;
    viewerEntry = undefined;
    viewerOpener = undefined;
    await tick();
    main.scrollTop = viewerScroll;
    (opener?.isConnected ? opener : main).focus({ preventScroll: true });
  }

  async function repairViewerIndex(file: GenomeFile) {
    await returnFromViewer();
    review([{ ...file, readiness: { ...file.readiness, index: "missing" } }]);
  }

  function watchLibraryJob(id: string) {
    if (scope.signal.aborted || refreshedFor.has(id) || libraryJobWatchers.has(id)) return;
    libraryJobWatchers.set(
      id,
      watchJob(
        id,
        () => {},
        (status) => {
          libraryJobWatchers.delete(id);
          if (status === "succeeded") refreshAfterConversion(id);
        }
      )
    );
  }

  function localToken() {
    return (
      (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__ ??
      document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ??
      ""
    );
  }

  function readTheme(): Theme {
    try {
      const saved = localStorage.getItem("wgse-next-theme");
      if (saved === "system" || saved === "light" || saved === "dark") return saved;
    } catch {
      /* The system setting works even with storage disabled. */
    }
    return "system";
  }

  function saveTheme(next: Theme) {
    theme = next;
    themeChosen = true;
    try {
      localStorage.setItem("wgse-next-theme", next);
    } catch {
      /* In-memory only. */
    }
    // The desktop server picks a new port each launch, so localStorage alone forgets the choice.
    if (!demo) {
      themeWrite = themeWrite
        .then(async () => {
          await desktop("state/save", { state: { colorTheme: next } }, scope.signal);
        })
        .catch(() => {});
    }
  }

  $effect(() => {
    document.documentElement.dataset.theme = theme === "system" ? (systemDark ? "dark" : "light") : theme;
    const title =
      route === "setup"
        ? settingsText.setup
        : route === "install"
          ? settingsText.tools
          : settings
            ? text.settings
            : examples
              ? referenceText.examples
              : references
                ? text.references
                : statesRoute
                  ? statesText.title
                  : jobsRoute
                    ? text.jobs
                    : tools
                      ? text.allTools
                      : guided
                        ? text.dnaTest
                        : ancestry
                          ? text.ancestry
                          : learn
                            ? text.learn
                            : access
                              ? accessText[access].title
                              : convert
                                ? text.convert
                                : adding
                                  ? text.add
                                  : (selection?.name ?? text.library);
    document.title = `${viewerEntry ? accessText.viewer.title : title} · ${text.title}`;
  });

  $effect(() => {
    const followJobs = route === "jobs";
    untrack(() => jobs.setTracking(followJobs));
  });

  async function loadDesktop(initial = false) {
    desktopError = false;
    try {
      desktopSettings = await desktop<DesktopSettings>("next/settings", {}, scope.signal);
      if (initial && !themeChosen && desktopSettings.colorTheme) theme = desktopSettings.colorTheme;
      if (initial && route === "library" && desktopSettings.network.consent === "pending") {
        location.replace("#setup");
      }
    } catch {
      if (!scope.signal.aborted) desktopError = true;
    }
  }

  function patchDesktop(patch: Partial<DesktopSettings>) {
    if (desktopSettings) desktopSettings = { ...desktopSettings, ...patch };
  }

  let sexRefresh: ReturnType<typeof setTimeout> | undefined;

  async function load(showLoading = true) {
    clearTimeout(sexRefresh);
    const requestId = ++loadId;
    const startedAt = Date.now();
    if (showLoading) loadState = "loading";
    try {
      const library = await readLibrary(scope.signal, libraryEdits);
      if (requestId !== loadId) return;
      if (!library) {
        loadState = "unavailable";
        return;
      }
      ({ people, unassigned, unlisted, version, disks } = library);
      const sexWork = (file: GenomeFile) => file.sex_pending || file.sex_refreshing;
      if (people.some(({ files }) => files.some(sexWork)) || unassigned.some(sexWork)) {
        sexRefresh = setTimeout(() => {
          if (!scope.signal.aborted) void load(false);
        }, 3_000);
      }
      libraryReadStartedAt = startedAt;
      disksStale = false;
      loadState = "ready";
      const jobs = new Set(
        library.people
          .flatMap((person) => person.files)
          .concat(library.unassigned)
          .flatMap((file) => (file.status === "being_made" && file.job ? [file.job] : []))
      );
      for (const [id, stop] of watchers) {
        if (!jobs.has(id)) {
          stop();
          watchers.delete(id);
          delete progress[id];
        }
      }
      for (const id of jobs) {
        if (!watchers.has(id))
          watchers.set(
            id,
            watchJob(
              id,
              (update) => {
                progress[id] = update;
              },
              () => void load(false)
            )
          );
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
    } finally {
      undoBusy = false;
    }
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

  onMount(() => {
    theme = readTheme();
    const changeTheme = () => {
      systemDark = systemTheme.matches;
    };
    let traversedLearnHash: string | undefined;
    const trackTraversal = ({ state }: PopStateEvent) => {
      // A new fragment can also emit popstate, but it does not have a visited entry.
      traversedLearnHash = learnHistory(state).learnVisit?.hash === location.hash ? location.hash : undefined;
    };
    const changeRoute = () => {
      if (route === "library" && !viewerEntry) libraryScroll = main.scrollTop;
      viewerEntry = undefined;
      viewerOpener = undefined;
      dismissEditor();
      fixes = undefined;
      learnTraversal = traversedLearnHash === location.hash;
      traversedLearnHash = undefined;
      route = location.hash.slice(1) || "library";
      if (!learnLocation(route))
        void tick().then(() => {
          main.focus({ preventScroll: true });
          main.scrollTop = route === "library" ? libraryScroll : 0;
        });
    };
    route = location.hash.slice(1) || "library";
    systemTheme.addEventListener("change", changeTheme);
    window.addEventListener("popstate", trackTraversal);
    window.addEventListener("hashchange", changeRoute);
    const updateEvent = "wgsextract-gui-check-for-updates";
    const checkForUpdates = () => {
      const tauri = (window as Window & { __TAURI__?: { core: { invoke: (name: string) => Promise<unknown> } } })
        .__TAURI__;
      updateError = false;
      // The shell validates the saved network consent before reaching the network.
      void tauri?.core.invoke("gfc_update_check_from_menu").catch(() => {
        updateError = true;
      });
    };
    if (!demo) window.addEventListener(updateEvent, checkForUpdates);
    const aboutEvent = "wgsextract-gui-show-about";
    const showAbout = () => {
      aboutOpen = true;
    };
    window.addEventListener(aboutEvent, showAbout);
    // The Library starts the CLI. Passive Jobs snapshots must not race that startup.
    void load().finally(() => {
      if (!scope.signal.aborted) jobs.start();
    });
    if (!demo) void loadDesktop(true);
    const diskTimer = setInterval(() => void refreshDisks(), 5_000);
    return () => {
      clearInterval(diskTimer);
      clearTimeout(sexRefresh);
      scope.abort();
      jobs.dispose();
      for (const stop of watchers.values()) stop();
      for (const stop of libraryJobWatchers.values()) stop();
      for (const stop of conversionWatchers.values()) stop();
      systemTheme.removeEventListener("change", changeTheme);
      window.removeEventListener("popstate", trackTraversal);
      window.removeEventListener("hashchange", changeRoute);
      window.removeEventListener(updateEvent, checkForUpdates);
      window.removeEventListener(aboutEvent, showAbout);
    };
  });
</script>

<a
  class="skip"
  href="#main"
  onclick={(event) => {
    event.preventDefault();
    main.focus();
  }}
>
  {text.skip}
</a>
<div class="app" class:app-setup={bareSetup}>
  {#if !bareSetup}
    <Sidebar
      people={orderedPeople}
      route={viewerEntry ? "viewer" : route}
      selection={viewerEntry ? null : (selection?.id ?? null)}
      {settings}
      {references}
      {tools}
      jobsRoute={!viewerEntry && jobsRoute}
      activeJobs={rail.count}
      running={rail.running && {
        ...rail.running,
        job: { ...rail.running.job, progress: jobs.progress(rail.running.job) },
      }}
      jobs={jobs.jobs}
      canAdd={canEdit}
      learn={!!learn}
      access={viewerEntry ? "viewer" : access}
      batchProgress={batch.progress}
      onSameRoute={viewerEntry ? returnFromViewer : undefined}
    />
    <TopBar
      {back}
      {people}
      {unassigned}
      canAdd={canEdit}
      ready={loadState === "ready" && !jobs.disconnected}
      computerLabel={demo && !__WGSE_REAL_PREVIEW__ ? text.preview : text.local}
      onClose={viewerEntry ? returnFromViewer : undefined}
      bind:closeButton={viewerBack}
      bind:parentLink
    />
  {/if}
  <main id="main" tabindex="-1" bind:this={main}>
    {#if viewerEntry}
      {@const file = viewerEntry.file}
      <div class="page" data-width="wide">
        <ViewerView
          entry={viewerEntry}
          theme={theme === "system" ? (systemDark ? "dark" : "light") : theme}
          repair={file?.location && canEdit ? () => repairViewerIndex(file) : undefined}
        />
      </div>
    {/if}
    <div class="page" data-width={pageWidth} hidden={!!viewerEntry}>
      {#if updateError}<p role="alert">{text.updateFailed}</p>{/if}
      {#if references}
        {#key examples}
          <References
            {demo}
            {examples}
            {people}
            {unassigned}
            downloadsActive={referenceDownloadsActive}
            requested={requestedReference}
            revision={referenceRevision}
            store={jobs}
            {jobsApi}
          />
        {/key}
      {:else if jobId}
        {#key jobId}
          <JobResult
            id={jobId}
            api={jobsApi}
            store={jobs}
            {people}
            inventory={files}
            {demo}
            workingCopyLabels={desktopSettings?.workingCopyLabels}
            onConversionChanged={refreshAfterConversion}
            onNewExport={prepareNewExport}
            openViewer={installed ? openViewer : undefined}
          />
        {/key}
      {:else if statesRoute}
        <StatesPage canAdd={canEdit} />
      {:else if jobsRoute}
        <JobsPage store={jobs} api={jobsApi} {people} inventory={files} {demo} />
      {:else if tools}
        <ToolsPage
          {route}
          {jobsApi}
          library={loadState === "ready" ? { people, unassigned, unlisted, version } : undefined}
          onSubmitted={watchLibraryJob}
        />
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
            <DnaTest
              person={guidedPerson}
              formKey={route}
              sources={dnaSources}
              submissions={dnaSubmissions}
              api={jobsApi}
              {demo}
            />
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
            <Convert
              person={convertPerson}
              fileId={convertFile}
              submissions={conversions}
              followUps={conversionFollowUps}
              {trackConversion}
              {installed}
              {historyRevision}
            />
          {/key}
        {/if}
      {:else if access}
        <DesktopAccess page={access} {people} {unassigned} open={installed ? openViewer : undefined} />
      {:else if learn && learnModule}
        {#await learnModule}
          <p role="status">{learnText.loading}</p>
        {:then { default: LearnPage }}
          <LearnPage {...learn} restoreScroll={learnTraversal} scroller={() => main} backLink={() => parentLink} />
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
          {#key route}<Ancestry
              person={ancestryPerson}
              fileId={ancestryFile}
              runs={ancestryRuns}
              {installed}
              {historyRevision}
            />{/key}
        {/if}
      {:else if route === "install"}
        <Tools
          {demo}
          docsAllowed={!!desktopSettings &&
            desktopSettings.network.consent !== "pending" &&
            desktopSettings.network.mode !== "off"}
        />
      {:else if settings}
        {#if demo}
          <h1>{route === "setup" ? settingsText.setup : text.settings}</h1>
          <p>{settingsText.demo}</p>
          {#if route === "settings"}
            <section class="utility-section">
              <h2>{settingsText.display}</h2>
              <div class="sheet utility-pad"><ThemeControl {theme} change={saveTheme} /></div>
            </section>
          {/if}
          <a href="#install">{settingsText.tools}</a>
        {:else if desktopSettings}
          {#if route === "setup"}
            <Setup
              settings={desktopSettings}
              changed={patchDesktop}
              canAdd={canEdit}
              hasAlignment={files.some((file) => ["BAM", "CRAM"].includes(file.tag.toUpperCase()))}
            />
          {:else}
            {#key JSON.stringify([desktopSettings.path, desktopSettings.target])}
              <Desktop settings={desktopSettings} changed={patchDesktop} {theme} changeTheme={saveTheme} />
            {/key}
          {/if}
        {:else if desktopError}
          <p role="alert">{settingsText.loadError}</p>
          <button type="button" onclick={() => loadDesktop()}>{text.retry}</button>
        {:else}
          <p role="status">{settingsText.loading}</p>
        {/if}
      {:else if adding && version}
        {#key route}
          <AddGenome
            people={orderedPeople}
            {initialPerson}
            {initialFiles}
            inventory={files}
            assignment={route.startsWith("add/file/")}
            {version}
            {installed}
            refresh={() => load(false)}
          />
        {/key}
      {:else}
        {#if !selection || loadState !== "ready"}
          <div class="heading library-heading">
            <div>
              <h1>{text.library}</h1>
              {#if loadState === "ready" && !route.startsWith("person/")}
                <p>{text.counts(people.length, files.length)} {text.libraryHelp}</p>
              {/if}
            </div>
            {#if canEdit && !route.startsWith("person/")}
              <a class="primary" href="#add"><Plus size={16} aria-hidden="true" />{text.add}</a>
            {:else if demo && loadState === "ready" && !route.startsWith("person/")}
              <button class="primary" type="button" disabled title={text.addLater}>
                <Plus size={16} aria-hidden="true" />{text.add}
              </button>
            {/if}
          </div>
        {/if}
        {#if feedback}
          <div class="library-feedback">
            <span role="status">{feedback}</span>
            {#if undo}<button type="button" class="quiet" disabled={undoBusy} onclick={undoUnlist}>
                {text.undo}
              </button>{/if}
            <button
              type="button"
              class="quiet"
              disabled={undoBusy}
              onclick={() => {
                feedback = "";
                undo = undefined;
                undoError = "";
                main.focus();
              }}
            >
              {text.dismiss}
            </button>
          </div>
        {/if}
        {#if undoError}<p class="library-edit-error" role="alert">{undoError}</p>{/if}
        {#if loadState === "loading"}
          <StateLoading label={text.loading} />
        {:else if loadState === "unavailable"}
          <p>{text.installed}</p>
          {#if !demo}<a class="primary classic" href="/classic/">{text.classic}</a>{/if}
        {:else if loadState === "error"}
          <StateNotice kind="failed" title={text.failed} announce="status">
            {#snippet actions()}
              <button type="button" class="job-button" onclick={() => load()}>{text.retry}</button>
              {#if !demo}<a class="job-button" href="/classic/">{text.classic}</a>{/if}
            {/snippet}
          </StateNotice>
        {:else if route.startsWith("person/") && !selection}
          <p>{text.personUnavailable}</p>
          <a class="back" href="#library">{text.allPeople}</a>
        {:else}
          {#if selection}
            {@const person = selection}
            <PersonPage
              {person}
              inventory={files}
              jobs={jobs.jobs}
              api={installed ? jobsApi : undefined}
              {review}
              unlist={canEdit ? unlist : undefined}
              edit={canEdit ? () => openEditor({ kind: "person", person }) : undefined}
              {installed}
              {historyRevision}
              {quickFix}
              openViewer={installed ? openViewer : undefined}
            />
          {:else}
            <LibraryPage
              people={orderedPeople}
              {unassigned}
              {unlisted}
              {files}
              jobs={jobs.jobs}
              {progress}
              {review}
              {disks}
              {disksStale}
              {installed}
              {historyRevision}
              canAdd={canEdit}
              {quickFix}
              {batch}
              openViewer={installed ? openViewer : undefined}
              confirmAnalysis={installed && canEdit ? confirmAnalysis : undefined}
              outputRoot={desktopSettings &&
                resolveWorkspaceDisplayPath(desktopSettings.values?.output_directory || "", {
                  users: desktopSettings.workspace,
                  bundle: desktopSettings.bundleWorkspace,
                })}
              unlist={canEdit ? unlist : undefined}
              restore={canEdit ? (file: GenomeFile) => openEditor({ kind: "file", file, listed: true }) : undefined}
            />
          {/if}
          {#if editor}
            <LibraryDialog {...editor} cancel={dismissEditor} reload={refreshLibrary} saved={edited} />
          {/if}
        {/if}
      {/if}
    </div>
    {#if fixes}<FixReview
        files={fixes}
        canEdit={installed && canEdit}
        close={() => {
          fixes = undefined;
        }}
        submitted={watchLibraryJob}
        unlist={canEdit ? unlist : undefined}
        owner={(id) => people.find((person) => person.files.some((file) => file.id === id))?.name}
        failure={repairFailure}
        reserved={batch.isReserved}
        checked={() => {
          void load(false);
        }}
      />{/if}
    {#if batchSheet}<BatchSheet
        plan={batchSheet}
        close={closeBatchSheet}
        submit={(consent: boolean) => {
          if (batchSheet) void batch.submit(batchSheet, consent);
        }}
      />{/if}
  </main>
</div>
{#if aboutOpen}<AboutDialog
    version={desktopSettings?.appVersion}
    close={() => {
      aboutOpen = false;
    }}
  />{/if}
