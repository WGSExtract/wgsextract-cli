<script lang="ts">
  import {
    captureScreenPng,
    isScreenCaptureDismissedError,
    supportsScreenCapture,
  } from "./settings/problem-report-screenshots.ts";
  import { reportRoutePattern } from "./settings/report-route-pattern.ts";
  import { settingsText } from "./settings/strings.ts";
  import { pollWhileVisible } from "./poll-visible.ts";
  import { onMount, tick, untrack, type Snippet } from "svelte";
  import { analyses, currentAnalysisSource } from "./batch/analyses.ts";
  import { eligibleItems } from "./batch/plan.ts";
  import { createBatchReview } from "./batch/review.svelte.ts";
  import { createBatchRun } from "./batch/run.svelte.ts";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { Plus } from "@lucide/svelte";
  import Sidebar from "./Sidebar.svelte";
  import { createConversionTracker } from "./guided/convert-jobs.ts";
  import { resultRevision } from "./guided/saved-results.svelte.ts";
  import { referenceRevisionFromJobs } from "./references/routes.ts";
  import { active, createJobsApi, type Job } from "./jobs/api.ts";
  import { createJobsStore, provideJobsStore } from "./jobs/store.svelte.ts";
  import { provideProgressClaims } from "./jobs/progress-claims.svelte.ts";
  import LibraryPage from "./routes/library/LibraryPage.svelte";
  import LibraryLimitNotice from "./components/LibraryLimitNotice.svelte";
  import { personHref } from "./routes/library/model.ts";
  import {
    repairKey,
    repairPlan,
    resolveLiveFixes,
    type QuickFix,
    type ReviewFixEntry,
  } from "./routes/library/repair-plan.ts";
  import Shell from "./components/Shell.svelte";
  import StateEmpty from "./components/StateEmpty.svelte";
  import StateLoading from "./components/StateLoading.svelte";
  import StateNotice from "./components/StateNotice.svelte";
  import { activeWork, sidebarLiveWork } from "./jobs/rail.ts";
  import { createStateSaver, readThemePreference, resolveAppRoute, writeThemePreference } from "./app-routing.ts";
  import { scrollIntoScrollParent } from "./scroll-into-view.ts";
  import {
    currentPath,
    currentRoute,
    installRouter,
    navigate,
    parseRoute,
    readLinkNamesPreference,
    replaceUrl,
    routeFromLocation,
    routeHref,
    setUseNamesInLinks,
    syncRouteEntities,
    syncRouteJobs,
    writeLinkNamesPreference,
  } from "./router.ts";
  import { createGuidedState } from "./tasks/guided-state.ts";
  import { healthTasks } from "./tasks/health.svelte.ts";
  import { acceptsDna, dnaSourcePath } from "./guided/dna-test.ts";
  import { localPath } from "./guided/operations.ts";
  import { changeVisibility, type LibraryAction } from "./library-edit.ts";
  import { staleLibraryMessage } from "./library-limit.ts";
  import { createBeingMadeWatchers } from "./being-made-watchers.ts";
  import {
    orderPeople,
    readDisks,
    readLibrary,
    type Disk,
    type GenomeFile,
    type JobUpdate,
    type LibraryReadResult,
    type Person,
  } from "./library.ts";
  import { rootDiagnosticMessage } from "./root-diagnostics.ts";
  import type { RootDiagnostic } from "./library.ts";
  import { text } from "./strings.ts";
  import { message } from "./locale.ts";
  import type { OpenViewer, ViewerEntry } from "./routes/access/viewer.ts";
  import { learnLocation } from "./routes/learn/routes.ts";
  import { learnHistory } from "./routes/learn/history.ts";
  import { text as learnText } from "./routes/learn/text.ts";
  import { useLanguage } from "./settings/language.svelte.ts";
  import ServerRecovery from "./settings/ServerRecovery.svelte";
  import SetupNotice from "./settings/SetupNotice.svelte";
  import * as toolSettingsRoutes from "./settings/dependency-route.ts";
  import { installAllowed, shouldQueueStartupAutoRunSetup } from "./settings/setup-run.ts";
  import { useUpdates } from "./settings/updates.svelte.ts";
  import { registerUnauthorizedHandler } from "./desktop-api.ts";
  import { desktop, desktopToken, isAuthStatusError, type DesktopSettings, type Theme } from "./settings/api.ts";
  import type { RemoteSessionInfo, RemoteSignOutControl } from "./settings/remote-access-api.ts";
  import { setDesktopLocation, startDesktopReads } from "./desktop-location.ts";
  import { provideLibraryCatalog } from "./library-catalog-context.ts";
  import { setSetupLabels } from "./settings/setup-labels.ts";
  import LazyView from "./LazyView.svelte";
  import {
    FileDetailPageRoute,
    PersonPageRoute,
    AboutDialogView,
    AddGenomeRoute,
    BatchSheetView,
    FixReviewView,
    LibraryDialogView,
    DesktopAccessRoute,
    JobResultRoute,
    JobsPageRoute,
    LearnPageRoute,
    ReferencesRoute,
    ReportIssuePageRoute,
    ReportIssuePanelRoute,
    SettingsPageRoute,
    StatesPageRoute,
    TaskRouteView,
    ToolsRoute,
    ViewerViewRoute,
  } from "./route-loaders.ts";
  import "./settings/utility.css";
  let { remoteSession, remoteSignOut }: { remoteSession?: RemoteSessionInfo; remoteSignOut?: RemoteSignOutControl } =
    $props();
  const hasDesktopToken = Boolean(desktopToken());
  const installed = $derived(hasDesktopToken || Boolean(remoteSession));
  const demo = import.meta.env.DEV && !hasDesktopToken && !untrack(() => remoteSession);
  const libraryEdits = $derived((hasDesktopToken && !remoteSession) || (demo && __WGSE_LIBRARY_EDITS__));
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let theme: Theme = $state("system");
  let themeChosen = false;
  const initialLinkNames = readLinkNamesPreference();
  setUseNamesInLinks(initialLinkNames);
  let linkNames = $state(initialLinkNames);
  let linkNamesChosen = false;
  let menuOpen = $state(false);
  let reportPanel = $state<{ capture?: Blob; description: string; error?: string }>();
  let reportOpening = false;
  let reportOpener: HTMLAnchorElement | undefined;
  async function openReportPanel(event: MouseEvent & { currentTarget: HTMLAnchorElement }) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (parseRoute(fragment).reportIssue) return;
    event.preventDefault();
    if (reportOpening || reportPanel) return;
    reportOpening = true;
    void ReportIssuePanelRoute.load().catch(() => undefined);
    reportOpener = event.currentTarget;
    menuOpen = false;
    // Close the mobile drawer before invoking the screen/window picker.
    document.querySelector<HTMLDialogElement>("#navigation-drawer[open]")?.close();
    const description = message("next.settings.reportPageContext", { page: reportRoutePattern(fragment) });
    let capture: Blob | undefined;
    let error: string | undefined;
    try {
      if (supportsScreenCapture()) capture = (await captureScreenPng({ signal: scope.signal })).blob;
    } catch (reason) {
      if (!isScreenCaptureDismissedError(reason)) error = settingsText.reportScreenshotCaptureError;
    } finally {
      reportOpening = false;
    }
    if (!scope.signal.aborted) reportPanel = { capture, description, error };
  }
  async function closeReportPanel() {
    reportPanel = undefined;
    if (matchMedia("(max-width: 800px)").matches) menuOpen = true;
    await tick();
    const opener = reportOpener?.isConnected
      ? reportOpener
      : document.querySelector<HTMLAnchorElement>('.sidebar a[href="/next/report-issue"]');
    opener?.focus();
  }
  let aboutOpen = $state(false);
  const showAbout = () => (aboutOpen = true);
  let systemDark = $state(systemTheme.matches);
  let fragment = $state(routeFromLocation(location.pathname, location.search));
  let batchRequest = $state(0);
  const dependency = $derived(installed ? toolSettingsRoutes.dependencyLocation(fragment) : undefined);
  const toolSettings = $derived(!!dependency || toolSettingsRoutes.isToolSettingsRoute(fragment));
  const route = $derived(dependency?.from ?? (toolSettings ? toolSettingsRoutes.toolSettingsRoute : fragment));
  const parsed = $derived(parseRoute(route));
  const initialNav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
  let learnTraversal = $state(
    initialNav?.type === "back_forward" && learnHistory(history.state).learnVisit?.path === currentPath()
  );
  let rootDiagnostics: RootDiagnostic[] = $state([]);
  let truncated = $state(false);
  let people: Person[] = $state([]);
  let unassigned: GenomeFile[] = $state([]);
  let unlisted: GenomeFile[] = $state([]);
  let version = $state<string>();
  let pickerScope = $state<string>();
  let loadId = 0;
  let libraryReadStartedAt: number | undefined;
  let editor = $state<{ action: LibraryAction; version: string }>();
  let fixes = $state<ReviewFixEntry[]>();
  let feedback = $state("");
  let undo = $state<{ fileId: string; version: string }>();
  let undoBusy = $state(false);
  let undoError = $state("");
  let disks: Disk[] = $state([]);
  let disksStale = $state(false);
  let progress: Record<string, JobUpdate> = $state({});
  let loadState: "loading" | "error" | "unavailable" | "ready" = $state("loading");
  let refreshing = $state(false);
  let refreshError = $state(false);
  let desktopSettings = $state<DesktopSettings>();
  let pendingAutoRunSetup = $state(false);
  const remote = $derived(Boolean(remoteSession) || desktopSettings?.remote === true);
  let desktopError = $state(false);
  let desktopSettingsStatus = $state<"loading" | "ready" | "error">("loading");
  useLanguage(hasDesktopToken, () => void loadDesktop());
  const updates = useUpdates(hasDesktopToken, () => desktopSettings?.network);
  let main: HTMLElement;
  let mainContent: HTMLElement;
  let libraryScroll = 0;
  let viewerEntry = $state.raw<ViewerEntry>();
  let viewerOpener: HTMLElement | undefined;
  let viewerScroll = 0;
  let viewerBack = $state<HTMLButtonElement>();
  let parentLink = $state<HTMLAnchorElement>();
  const beingMadeWatchers = createBeingMadeWatchers({
    watch: (id, update, finished, options) =>
      jobs.watchJob(id, update, finished, typeof options === "function" ? options : options?.onStopped),
    onProgress: (id, update) => {
      progress[id] = update;
    },
    onClearProgress: (id) => {
      delete progress[id];
    },
    onRefresh: () => {
      void load(false);
    },
  });
  const libraryJobWatchers = new SvelteMap<string, () => void>();
  const guided = createGuidedState();
  const { dnaSubmissions, dnaSources, conversions } = guided;
  function prepareNewExport(job: Job, source?: string, person?: Person) {
    if (!source || !localPath(source) || !acceptsDna(source)) return;
    if (person && !person.files.some((file) => dnaSourcePath(file) === source && file.status === "ready")) return;
    dnaSources.set(person ? `dna-test/${person.id}` : "dna-test", source);
    const previous = dnaSubmissions.get(source);
    if (previous?.state === "submitted" && previous.id === job.id && !active(job)) dnaSubmissions.delete(source);
  }
  const scope = new AbortController();
  const persistState = createStateSaver(demo, () => desktopSettings?.bundleGeneration, scope.signal);
  const orderedPeople = $derived(orderPeople(people));
  const bareSetup = $derived(!viewerEntry && parsed.path === "setup");
  const serverFailed = $derived.by(() => installed && (loadState === "error" || loadState === "unavailable"));
  const canEdit = $derived.by(() => !remote && libraryEdits && loadState === "ready" && Boolean(version));
  const adding = $derived(!remote && libraryEdits && parsed.isAdding);
  const files = $derived(people.flatMap((person) => person.files).concat(unassigned));
  const liveFixes = $derived(resolveLiveFixes(fixes, files));
  const handleUnauthorized = () => {
    if (remoteSession) remoteSignOut?.signOut(true);
  };
  $effect(() => registerUnauthorizedHandler(handleUnauthorized));
  const jobsApi = createJobsApi(demo, desktopToken, handleUnauthorized);
  const jobs = provideJobsStore(createJobsStore(jobsApi));
  const progressClaims = provideProgressClaims();
  const refreshJobs = () => void jobs.refresh();
  const resolved = $derived(
    resolveAppRoute({
      route,
      liveRoute: currentRoute(),
      parsed,
      people,
      unassigned,
      jobs: jobs.jobs.values(),
      jobsUpdated: jobs.updated,
      viewerEntry,
      adding,
      toolSettings,
      dependencyFrom: dependency?.from,
    })
  );
  // Props from the route alone, so library and job refreshes don't rerun the lesson's focus restoration (#2381).
  const learnRoute = $derived(learnLocation(route));
  // Primitive job id barrier so unrelated resolveAppRoute object churn doesn't reset JobResult's fetch effect.
  const activeJobId = $derived(resolved.jobId);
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

  const trackConversion = createConversionTracker(
    conversions,
    conversionWatchers,
    scope.signal,
    refreshAfterConversion
  );

  setDesktopLocation({
    installed: hasDesktopToken || Boolean(untrack(() => remoteSession)),
    remote: () => remote,
    settings: () => desktopSettings,
    settingsStatus: () => desktopSettingsStatus,
    settingsError: () => desktopError,
    patchSettings: patchDesktop,
    jobs,
  });
  provideLibraryCatalog({
    people: () => orderedPeople,
    unassigned: () => unassigned,
    pickerScope: () => (loadState === "ready" && !refreshing && !refreshError ? pickerScope : undefined),
    workspaceRevision: () => desktopSettings?.workspaceRevision,
    loading: () => loadState === "loading",
    truncated: () => truncated,
    accessOnly: () => (desktopSettings ? Boolean(desktopSettings.allowedRootsAccessOnly) : undefined),
  });
  const batch = createBatchRun(
    () => jobs.jobs,
    refreshJobs,
    (item) => {
      if (!item.resultHref) return files.some((file) => repairKey(file) === item.sourceKey);
      const person = people.find(({ id }) => id === item.person?.id);
      const op = item.eligibility.kind === "eligible" && item.eligibility.op;
      const analysis = analyses.find((recipe) => recipe.op === op);
      return !!(person && analysis && currentAnalysisSource(analysis, person, item));
    },
    (id) => jobsApi.cancel(id),
    (id, signal) => jobs.waitForJob(id, signal)
  );
  const callerBatch = createBatchRun(
    () => jobs.jobs,
    refreshJobs,
    () => true,
    (id) => jobsApi.cancel(id),
    (id, signal) => jobs.waitForJob(id, signal)
  );
  const batchReview = createBatchReview(() => mainContent, batch, callerBatch);
  const repairFailures = new SvelteMap<string, string>();
  const repairFailure = (file: GenomeFile) => repairFailures.get(repairKey(file));
  const libraryRepairs = $derived(
    repairPlan(orderedPeople, unassigned, (file) =>
      batch.isReserved(file.id) ? message("next.library.indexSubmissionChecking") : repairFailure(file)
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
          open: (opener: HTMLElement, person?: string) =>
            batchReview.open(
              {
                ...libraryRepairs,
                items: libraryRepairs.items.filter((item) => person === undefined || item.person?.id === person),
              },
              opener
            ),
        }
      : undefined
  );

  const historyRevision = $derived(resultRevision(jobs.snapshot));
  const rail = $derived(activeWork(jobs.disconnected ? [] : jobs.jobs.values(), people, files, jobs.dismissed));
  const sidebarWork = $derived(
    sidebarLiveWork(rail, jobs, resolved, loadState, people, unassigned, batch.progress, progressClaims.ids)
  );
  const referenceRevision = $derived(referenceRevisionFromJobs(jobs.snapshot));
  const referenceDownloadsActive = $derived(jobs.snapshot.some((job) => job.op === "ref/get" && active(job)));
  const activeRealigns = $derived(
    jobs.disconnected
      ? ""
      : jobs.snapshot
          .filter((job) => job.op === "reads/realign" && active(job))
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

  function review(selected: GenomeFile[], options?: { syntheticMissing?: true }) {
    fixes = selected.map((file) => ({
      file,
      ...(options?.syntheticMissing ? { syntheticMissing: true } : {}),
    }));
  }

  const openViewer: OpenViewer = (entry, opener) => {
    if (!installed || remote || viewerEntry) return false;
    viewerScroll = main.scrollTop;
    [viewerOpener, viewerEntry] = [opener, entry];
    void tick().then(() => {
      main.scrollTop = 0;
      viewerBack?.focus({ preventScroll: true });
    });
    return true;
  };

  async function returnFromViewer() {
    const opener = viewerOpener;
    viewerEntry = undefined;
    viewerOpener = undefined;
    await tick();
    main.scrollTop = viewerScroll;
    (opener?.isConnected ? opener : mainContent).focus({ preventScroll: true });
  }

  async function repairViewerIndex(file: GenomeFile) {
    await returnFromViewer();
    review([{ ...file, readiness: { ...file.readiness, index: "missing" } }], { syntheticMissing: true });
  }

  function watchLibraryJob(id: string) {
    if (scope.signal.aborted || refreshedFor.has(id) || libraryJobWatchers.has(id)) return;
    let stopped = false;
    let handle: (() => void) | undefined;
    const remove = () => {
      stopped = true;
      if (libraryJobWatchers.get(id) === handle) libraryJobWatchers.delete(id);
    };
    handle = jobs.watchJob(
      id,
      () => {},
      (status) => {
        remove();
        if (status === "succeeded") {
          refreshAfterConversion(id);
          void jobs.refresh();
        }
      },
      remove
    );
    if (!stopped) libraryJobWatchers.set(id, handle);
  }

  function saveTheme(next: Theme) {
    theme = next;
    themeChosen = true;
    writeThemePreference(next);
    // The desktop server picks a new port each launch, so localStorage alone forgets the choice.
    if (!remote) persistState({ colorTheme: next });
  }

  function saveLinkNames(next: boolean) {
    linkNames = next;
    linkNamesChosen = true;
    setUseNamesInLinks(next);
    writeLinkNamesPreference(next);
    if (!remote) persistState({ useNamesInLinks: next });
  }

  $effect(() => {
    syncRouteEntities(people, unassigned);
    syncRouteJobs(jobs.snapshot);
  });

  $effect(() => {
    if (loadState === "ready" && resolved.canonicalHref) replaceUrl(resolved.canonicalHref);
  });

  $effect(() => {
    document.documentElement.dataset.theme = theme === "system" ? (systemDark ? "dark" : "light") : theme;
    document.title = resolved.title;
  });

  $effect(() => {
    const followJobs = route === "jobs";
    untrack(() => jobs.setTracking(followJobs));
  });

  async function loadDesktop(initial = false) {
    desktopError = false;
    desktopSettingsStatus = "loading";
    try {
      desktopSettings = await desktop<DesktopSettings>("next/settings", {}, scope.signal);
      desktopSettingsStatus = "ready";
      setSetupLabels(desktopSettings.setupLabels);
      healthTasks.connect(
        desktopSettings.healthTasksConsentVersion ?? desktopSettings.healthTasksAcknowledged,
        (version) => {
          if (!remote) persistState({ healthTasksAcknowledged: true, healthTasksConsentVersion: version });
        }
      );
      jobs.restoreDismissals(desktopSettings.dismissedJobIDs, desktopSettings.bundleGeneration);
      if (initial && !themeChosen && desktopSettings.colorTheme) theme = desktopSettings.colorTheme;
      if (initial && !linkNamesChosen && typeof desktopSettings.useNamesInLinks === "boolean") {
        linkNames = desktopSettings.useNamesInLinks;
        setUseNamesInLinks(linkNames);
      }
      if (initial && parsed.isLibrary && desktopSettings.network.consent === "pending") {
        navigate("setup", { replace: true });
      } else if (shouldQueueStartupAutoRunSetup({ initial, remote, settings: desktopSettings })) {
        pendingAutoRunSetup = true;
        if (parsed.isLibrary) navigate("setup", { replace: true });
      }
    } catch (reason) {
      if (remoteSession && isAuthStatusError(reason)) remoteSignOut?.signOut(true);
      else if (!scope.signal.aborted) {
        desktopError = true;
        desktopSettingsStatus = "error";
      }
    }
  }

  function patchDesktop(patch: Partial<DesktopSettings>) {
    if (desktopSettings) desktopSettings = { ...desktopSettings, ...patch };
  }
  function afterSetup(core: boolean) {
    void load(false);
    if (core) void loadDesktop();
    if (core) updates.retry();
  }

  let stopSexRefresh: (() => void) | undefined;
  let metadataPending = false;
  let libraryLoadSettled: Promise<void> | undefined;
  let latestLibraryLoad: Promise<LibraryReadResult | undefined> | undefined;

  function applyLibrarySnapshot(library: LibraryReadResult, startedAt: number, retryStopped: boolean) {
    rootDiagnostics = library.root_diagnostics ?? [];
    truncated = library.truncated === true;
    const previousDisks = disks;
    ({ people, unassigned, unlisted, version, pickerScope } = library);
    disks = library.stale && previousDisks.length > 0 ? previousDisks : library.disks;
    const sexWork = (file: GenomeFile) => file.sex_pending || file.sex_refreshing;
    metadataPending = !library.stale && (people.some(({ files }) => files.some(sexWork)) || unassigned.some(sexWork));
    if (metadataPending && !stopSexRefresh) {
      stopSexRefresh = pollWhileVisible(
        async () => {
          if (!metadataPending) {
            stopSexRefresh = undefined;
            return null;
          }
          // Share an outstanding refresh instead of invalidating its caller's request ID.
          if (libraryLoadSettled) await libraryLoadSettled;
          else if (!scope.signal.aborted) await load(false);
          if (metadataPending) return 3_000;
          stopSexRefresh = undefined;
          return null;
        },
        3_000,
        { immediate: false, signal: scope.signal }
      );
    }
    libraryReadStartedAt = startedAt;
    if (!library.stale) disksStale = false;
    refreshError = false;
    loadState = "ready";
    beingMadeWatchers.sync(library, { remote, retryStopped });
  }

  function markRefreshFailed() {
    refreshing = false;
    refreshError = true;
  }

  async function revalidateLibrary(requestId: number, retryStopped: boolean) {
    const startedAt = Date.now();
    try {
      const fresh = await readLibrary(scope.signal, libraryEdits && !remote, remote, { staleOk: false });
      if (requestId !== loadId) return;
      if (!fresh) {
        markRefreshFailed();
        return;
      }
      applyLibrarySnapshot(fresh, startedAt, retryStopped);
      refreshing = false;
    } catch (reason) {
      if (remoteSession && isAuthStatusError(reason)) remoteSignOut?.signOut(true);
      else if (requestId === loadId && !scope.signal.aborted) markRefreshFailed();
    }
  }

  function load(showLoading = true, options?: { staleOk?: boolean; retryStopped?: boolean }) {
    const pending = performLibraryLoad(showLoading, options);
    latestLibraryLoad = pending;
    return pending;
  }

  async function performLibraryLoad(
    showLoading: boolean,
    options?: { staleOk?: boolean; retryStopped?: boolean }
  ): Promise<LibraryReadResult | undefined> {
    let settleLoad: (() => void) | undefined;
    const currentLoadSettled = new Promise<void>((resolve) => {
      settleLoad = resolve;
    });
    libraryLoadSettled = currentLoadSettled;
    const requestId = ++loadId;
    const startedAt = Date.now();
    const hadData = loadState === "ready";
    const showFullLoading = showLoading && !hadData;
    const retryStopped = options?.retryStopped ?? showLoading;
    refreshError = false;
    if (showFullLoading) loadState = "loading";
    else if (hadData) refreshing = true;
    try {
      const library = await readLibrary(scope.signal, libraryEdits && !remote, remote, {
        staleOk: options?.staleOk,
      });
      // A newer read owns the inventory now; give this caller its outcome.
      if (requestId !== loadId) return latestLibraryLoad;
      if (!library) {
        if (hadData) markRefreshFailed();
        else {
          refreshing = false;
          loadState = "unavailable";
        }
        return;
      }
      applyLibrarySnapshot(library, startedAt, retryStopped);
      if (library.stale) {
        refreshing = true;
        void revalidateLibrary(requestId, retryStopped);
        return library;
      }
      refreshing = false;
      return library;
    } catch (reason) {
      if (remoteSession && isAuthStatusError(reason)) remoteSignOut?.signOut(true);
      else if (requestId === loadId && !scope.signal.aborted) {
        if (hadData) markRefreshFailed();
        else {
          refreshing = false;
          loadState = "error";
        }
      }
      if (requestId !== loadId) return latestLibraryLoad;
    } finally {
      settleLoad?.();
      if (libraryLoadSettled === currentLoadSettled) libraryLoadSettled = undefined;
    }
  }

  function openEditor(action: LibraryAction) {
    if (canEdit && version) editor = { action, version };
  }
  const unlist = (file: GenomeFile) => openEditor({ kind: "file", file, listed: false });
  const dismissEditor = () => {
    editor = undefined;
  };
  function refreshLibrary() {
    dismissEditor();
    if (adding) navigate("");
    void load(false, { retryStopped: true });
  }

  async function edited(message: string, options?: { removed?: boolean; undo?: typeof undo }) {
    dismissEditor();
    undoError = "";
    feedback = message;
    undo = options?.undo;
    if (options?.removed) navigate("");
    await load(false);
    if (options?.removed || options?.undo) mainContent.focus();
  }

  async function undoUnlist() {
    if (!undo || undoBusy) return;
    undoBusy = true;
    undoError = "";
    const { fileId, version: receipt } = undo;
    try {
      await changeVisibility(fileId, true, receipt, scope.signal);
      await edited(text.fileRestored);
      mainContent.focus();
    } catch (reason) {
      if (scope.signal.aborted) return;
      const problem = staleLibraryMessage(reason);
      if (problem) {
        undo = undefined;
        undoError = problem;
        await load(false);
        mainContent.focus();
      } else {
        undoError = text.libraryEditFailed;
      }
    } finally {
      undoBusy = false;
    }
  }

  async function refreshDisks() {
    // A pending metadata refresh includes disks; its visible tick performs the shared read.
    if (remote || !parsed.isLibrary || loadState !== "ready" || document.hidden || metadataPending || refreshing)
      return;
    try {
      disks = await readDisks(AbortSignal.any([scope.signal, AbortSignal.timeout(3_000)]));
      disksStale = false;
    } catch {
      if (!scope.signal.aborted) disksStale = true;
    }
  }

  function decodeHashId(hash: string): string | undefined {
    if (hash.length <= 1) return undefined;
    try {
      return decodeURIComponent(hash.slice(1));
    } catch {
      return undefined;
    }
  }

  function redirectLegacyBatchHash(): boolean {
    if (
      parseRoute(routeFromLocation(location.pathname, location.search)).isLibrary &&
      ["#batch-analysis", "#library-batch-operation"].includes(location.hash)
    ) {
      // A new token reopens the picker even when the URL already reads tasks?batch=1.
      batchRequest += 1;
      navigate("tasks?batch=1", { replace: true });
      return true;
    }
    return false;
  }

  function redirectLegacyReportIssueHash(): boolean {
    if (
      typeof location !== "undefined" &&
      parseRoute(routeFromLocation(location.pathname, location.search)).path === "settings" &&
      location.hash === "#report-issue" &&
      installed &&
      !remote
    ) {
      navigate("report-issue", { replace: true });
      return true;
    }
    return false;
  }

  $effect(() => {
    if (parsed.reportIssue && (!installed || remote)) {
      navigate(installed ? "settings" : "", { replace: true });
    }
  });

  onMount(() => {
    theme = readThemePreference();
    const changeTheme = () => {
      systemDark = systemTheme.matches;
    };
    const onHashChange = () => {
      if (!redirectLegacyBatchHash()) redirectLegacyReportIssueHash();
    };
    const stopRouter = installRouter(({ route: next, fromPopState, state }) => {
      if (parsed.isLibrary && !viewerEntry) libraryScroll = main.scrollTop;
      viewerEntry = undefined;
      viewerOpener = undefined;
      dismissEditor();
      fixes = undefined;
      if (redirectLegacyBatchHash() || redirectLegacyReportIssueHash()) return;
      learnTraversal = fromPopState && learnHistory(state).learnVisit?.path === currentPath();
      const returning = dependency?.from === next || resolved.canonicalDependencyFrom === next;
      fragment = next;
      if (!learnLocation(next))
        void tick().then(() => {
          const hashId = decodeHashId(location.hash);
          const hashTarget = hashId ? document.getElementById(hashId) : null;
          if (hashTarget && main.contains(hashTarget)) {
            scrollIntoScrollParent(hashTarget, { block: "start" });
            const focusTarget = hashTarget.querySelector<HTMLElement>("[tabindex='-1']") ?? hashTarget;
            focusTarget.focus({ preventScroll: true });
          } else {
            const requestedTarget =
              document.activeElement instanceof HTMLElement &&
              main.contains(document.activeElement) &&
              document.activeElement.hasAttribute("data-requested");
            if (!requestedTarget) {
              mainContent.focus({ preventScroll: true });
              main.scrollTop = parseRoute(next).isLibrary ? libraryScroll : 0;
            }
          }
          if (returning) window.dispatchEvent(new Event(toolSettingsRoutes.dependencyRecheck));
        });
    });
    fragment = routeFromLocation(location.pathname, location.search);
    if (!redirectLegacyBatchHash()) redirectLegacyReportIssueHash();
    window.addEventListener("hashchange", onHashChange);
    systemTheme.addEventListener("change", changeTheme);
    const aboutEvent = "wgsextract-gui-show-about";
    window.addEventListener(aboutEvent, showAbout);
    // The Library starts the CLI. Passive Jobs snapshots must not race that startup.
    void startDesktopReads(
      demo ? undefined : () => loadDesktop(true),
      () => load(true, { staleOk: installed }),
      () => jobs.start(),
      scope.signal
    );
    const stopDiskPoll = pollWhileVisible(() => refreshDisks(), 5_000, { immediate: false, signal: scope.signal });
    return () => {
      stopDiskPoll();
      stopSexRefresh?.();
      scope.abort();
      jobs.dispose();
      updates.dispose();
      beingMadeWatchers.dispose();
      for (const stop of libraryJobWatchers.values()) stop();
      for (const stop of conversionWatchers.values()) stop();
      window.removeEventListener("hashchange", onHashChange);
      systemTheme.removeEventListener("change", changeTheme);
      stopRouter();
      window.removeEventListener(aboutEvent, showAbout);
    };
  });
</script>

{#snippet programToolsPage()}
  {#key dependency?.tool}
    <LazyView loader={ToolsRoute} loadingLabel={text.loading}>
      {#snippet children(Tools)}
        <Tools
          {demo}
          settings={desktopSettings}
          docsAllowed={installAllowed(desktopSettings?.network)}
          requested={dependency?.tool}
          returnTo={resolved.canonicalDependencyFrom && routeHref(resolved.canonicalDependencyFrom)}
          changed={() => afterSetup(false)}
        />
      {/snippet}
    </LazyView>
  {/key}
{/snippet}

{#snippet settingsPage(path: string)}
  <LazyView loader={SettingsPageRoute} loadingLabel={text.loading}>
    {#snippet children(SettingsPage)}
      <SettingsPage
        route={path}
        {demo}
        state={desktopSettings}
        failed={desktopError}
        retry={() => void loadDesktop()}
        patch={patchDesktop}
        {theme}
        {saveTheme}
        {linkNames}
        {saveLinkNames}
        update={updates.visible}
        checkUpdate={updates.checkManual}
        recovered={afterSetup}
        autoRunSetup={pendingAutoRunSetup}
        consumeAutoRunSetup={() => {
          pendingAutoRunSetup = false;
        }}
        canAdd={canEdit}
        {remoteSignOut}
      />
    {/snippet}
  </LazyView>
{/snippet}

{#if reportPanel}
  {@const panelDraft = reportPanel}
  <LazyView loader={ReportIssuePanelRoute}>
    {#snippet fallback()}{/snippet}
    {#snippet failed()}{#await Promise.resolve().then(closeReportPanel)}{/await}{/snippet}
    {#snippet children(ReportIssuePanel)}
      <ReportIssuePanel
        state={desktopSettings}
        failed={desktopError}
        retry={() => void loadDesktop()}
        initialCapture={panelDraft.capture}
        initialDescription={panelDraft.description}
        initialCaptureError={panelDraft.error}
        onClose={() => void closeReportPanel()}
      />
    {/snippet}
  </LazyView>
{/if}

<Shell
  bind:menuOpen
  {bareSetup}
  focusMain={() => mainContent.focus()}
  back={resolved.back}
  {people}
  {unassigned}
  canAdd={canEdit}
  ready={loadState === "ready" && !jobs.disconnected}
  disconnected={loadState === "error" || loadState === "unavailable" || jobs.disconnected}
  {remote}
  onClose={viewerEntry ? returnFromViewer : undefined}
  bind:closeButton={viewerBack}
  bind:parentLink
>
  {#snippet navigation(compact: boolean)}
    <Sidebar
      people={orderedPeople}
      route={viewerEntry ? "viewer" : route}
      selection={viewerEntry ? null : (resolved.selection?.id ?? resolved.filePerson?.id ?? null)}
      settings={parsed.settings && !toolSettings}
      onReportIssue={openReportPanel}
      reportIssue={parsed.reportIssue && installed && !remote && !toolSettings}
      referenceSection={toolSettings ? null : resolved.refSection}
      tasks={Boolean(parsed.tasks || parsed.task || parsed.gene) && !toolSettings}
      programTools={toolSettings}
      jobsRoute={!viewerEntry && parsed.jobsRoute}
      activeJobs={rail.count}
      attentionJobs={rail.attention}
      running={sidebarWork.running}
      personWork={rail.byPerson}
      canAdd={canEdit}
      learn={!!resolved.learn}
      access={viewerEntry ? "viewer" : parsed.access}
      batchProgress={sidebarWork.batchProgress}
      onSameRoute={viewerEntry ? returnFromViewer : undefined}
      {compact}
      updateVersion={updates.visible?.availableVersion ?? undefined}
      {showAbout}
      {remote}
      disconnected={loadState === "error" || loadState === "unavailable" || jobs.disconnected}
      {remoteSignOut}
    />
  {/snippet}
  {#snippet children(topBar: Snippet)}
    <main id="main" bind:this={main}>
      {@render topBar()}
      <!-- Start keyboard navigation after the banner without changing Learn's scroll container. -->
      <div id="main-content" tabindex="-1" bind:this={mainContent}></div>
      <!-- Setup reads and explains its own status; a hidden notice there would repeat its requests. -->
      {#if installed && desktopSettings && desktopSettings.network.consent !== "pending" && !bareSetup}
        <SetupNotice settings={desktopSettings} />
      {/if}
      {#if viewerEntry}
        {@const activeEntry = viewerEntry}
        {@const file = activeEntry.file}
        <div class="page" data-width="wide">
          <LibraryLimitNotice />
          <LazyView loader={ViewerViewRoute} loadingLabel={text.loading}>
            {#snippet children(ViewerView)}
              <ViewerView
                entry={activeEntry}
                theme={theme === "system" ? (systemDark ? "dark" : "light") : theme}
                repair={file?.location && canEdit ? () => repairViewerIndex(file) : undefined}
              />
            {/snippet}
          </LazyView>
        </div>
      {/if}
      {#if dependency?.from}
        <div class="page" data-width="inventory">{@render programToolsPage()}</div>
      {/if}
      <div class="page" data-width={resolved.pageWidth} hidden={!!viewerEntry || !!dependency?.from}>
        {#if !parsed.settings && !learnRoute && !parsed.reportIssue && !toolSettings && route !== "setup"}<LibraryLimitNotice
          />{/if}
        {#if updates.failed}<p role="alert">{text.updateFailed}</p>{/if}
        {#if serverFailed && !parsed.settings && !resolved.learn && !parsed.access && (parsed.tasks || parsed.task || parsed.gene || resolved.refSection || parsed.jobsRoute)}
          <ServerRecovery retry={() => void load()} />
        {/if}
        {#if resolved.refSection}
          {@const refSection = resolved.refSection}
          {#key refSection}
            <LazyView loader={ReferencesRoute} loadingLabel={text.loading}>
              {#snippet children(References)}
                <References
                  {demo}
                  section={refSection}
                  {people}
                  {unassigned}
                  downloadsActive={referenceDownloadsActive}
                  requested={parsed.query.get("genome")}
                  revision={referenceRevision}
                  store={jobs}
                  {jobsApi}
                />
              {/snippet}
            </LazyView>
          {/key}
        {:else if toolSettings && !dependency?.from}
          {@render programToolsPage()}
        {:else if resolved.jobAmbiguous}
          <StateEmpty title={text.jobAmbiguous}>
            {#snippet actions()}<a class="job-button" href="/next/jobs">{text.jobs}</a>{/snippet}
          </StateEmpty>
        {:else if resolved.jobResolving}
          <StateLoading label={text.loading} />
        {:else if activeJobId}
          {#key activeJobId}
            <LazyView loader={JobResultRoute} loadingLabel={text.loading}>
              {#snippet children(JobResult)}
                <JobResult
                  id={activeJobId}
                  api={jobsApi}
                  store={jobs}
                  {people}
                  inventory={files}
                  {demo}
                  workingCopyLabels={desktopSettings?.workingCopyLabels}
                  onConversionChanged={refreshAfterConversion}
                  onNewExport={prepareNewExport}
                  openViewer={installed && !remote ? openViewer : undefined}
                />
              {/snippet}
            </LazyView>
          {/key}
        {:else if parsed.statesRoute}
          <LazyView loader={StatesPageRoute} loadingLabel={text.loading}>
            {#snippet children(StatesPage)}
              <StatesPage canAdd={canEdit} />
            {/snippet}
          </LazyView>
        {:else if parsed.jobsRoute}
          <LazyView loader={JobsPageRoute} loadingLabel={text.loading}>
            {#snippet children(JobsPage)}
              <JobsPage store={jobs} api={jobsApi} {people} inventory={files} {demo} />
            {/snippet}
          </LazyView>
        {:else if parsed.tasks || parsed.task || parsed.gene}
          <LazyView loader={TaskRouteView} loadingLabel={text.loading}>
            {#snippet children(TaskRoute)}
              <TaskRoute
                {route}
                {parsed}
                {resolved}
                loading={loadState === "loading"}
                tools={{
                  jobsApi,
                  jobs: jobs.jobs,
                  jobsReady: jobs.updated !== undefined,
                  library: loadState === "ready" ? { people, unassigned, unlisted, version, truncated } : undefined,
                  onSubmitted: watchLibraryJob,
                  openViewer: installed && !remote ? openViewer : undefined,
                  batch: callerBatch,
                  confirmBatch: batchReview.open,
                }}
                {batch}
                {batchRequest}
                confirmAnalysis={installed && canEdit ? batchReview.open : undefined}
                guided={{ ...guided, trackConversion, api: jobsApi, demo, installed, historyRevision }}
              />
            {/snippet}
          </LazyView>
        {:else if parsed.access}
          {@const accessPage = parsed.access}
          <LazyView loader={DesktopAccessRoute} loadingLabel={text.loading}>
            {#snippet children(DesktopAccess)}
              <DesktopAccess
                page={accessPage}
                {people}
                {unassigned}
                open={installed && !remote ? openViewer : undefined}
              />
            {/snippet}
          </LazyView>
        {:else if learnRoute}
          <!-- An import with no reactive input: an {#await} that reruns remounts the lesson and moves focus (#2381). -->
          <LazyView loader={LearnPageRoute}>
            {#snippet fallback()}<p role="status">{learnText.loading}</p>{/snippet}
            {#snippet failed()}<p role="alert">{learnText.loadFailed}</p>{/snippet}
            {#snippet children(LearnPage)}
              <LearnPage
                {...learnRoute}
                restoreScroll={learnTraversal}
                scroller={() => main}
                backLink={() => parentLink}
              />
            {/snippet}
          </LazyView>
        {:else if parsed.reportIssue && installed && !remote}
          {#if !reportPanel}
            <LazyView loader={ReportIssuePageRoute} loadingLabel={text.loading}>
              {#snippet children(ReportIssuePage)}
                <ReportIssuePage state={desktopSettings} failed={desktopError} retry={() => void loadDesktop()} />
              {/snippet}
            </LazyView>
          {/if}
        {:else if parsed.reportIssue && installed}
          {@render settingsPage("settings")}
        {:else if parsed.settings}
          {@render settingsPage(route)}
        {:else if adding && resolved.addAmbiguous}
          <p role="alert">{text.linkAmbiguous}</p>
          <a class="back" href="/next/add">{text.add}</a>
        {:else if adding && version}
          {@const addVersion = version}
          {#key parsed.path}
            <LazyView loader={AddGenomeRoute} loadingLabel={text.loading}>
              {#snippet children(AddGenome)}
                <AddGenome
                  people={orderedPeople}
                  initialPerson={resolved.initialPerson}
                  initialFiles={resolved.initialFiles}
                  inventory={files}
                  assignment={Boolean(parsed.assignFileSlug)}
                  version={addVersion}
                  {installed}
                  refresh={() => load(false)}
                />
              {/snippet}
            </LazyView>
          {/key}
        {:else}
          {#if (!resolved.selection && !resolved.file) || loadState !== "ready"}
            <div class="heading library-heading">
              <div>
                <h1>{text.library}</h1>
                {#if loadState === "ready" && !parsed.personSlug && !parsed.fileRoute}
                  <p>{text.counts(people.length, files.length)} {text.libraryHelp}</p>
                {/if}
              </div>
              {#if canEdit && !parsed.personSlug && !parsed.fileRoute && (loadState !== "ready" || people.length || files.length || truncated)}
                <a class="primary" href="/next/add"><Plus size={16} aria-hidden="true" />{text.add}</a>
              {:else if demo && !canEdit && loadState === "ready" && !parsed.personSlug && !parsed.fileRoute}
                <button class="primary" type="button" disabled title={text.addLater}>
                  <Plus size={16} aria-hidden="true" />{text.add}
                </button>
              {/if}
            </div>
          {/if}
          {#each rootDiagnostics as diagnostic, index (`${index}:${rootDiagnosticMessage(diagnostic)}`)}
            <div class="library-feedback" role="alert">{rootDiagnosticMessage(diagnostic)}</div>
          {/each}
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
                  mainContent.focus();
                }}
              >
                {text.dismiss}
              </button>
            </div>
          {/if}
          {#if undoError}<p class="library-edit-error" role="alert">{undoError}</p>{/if}
          {#if loadState === "ready" && refreshError}
            <div class="library-feedback" role="alert">
              <span>{text.failed}</span>
              <button type="button" class="quiet" onclick={() => void load(false, { retryStopped: true })}>
                {text.retry}
              </button>
              <button type="button" class="quiet" onclick={() => (refreshError = false)}>
                {text.dismiss}
              </button>
            </div>
          {/if}
          {#if loadState === "ready" && refreshing}
            <p class="library-refreshing" role="status" aria-live="polite">{text.refreshing}</p>
          {/if}
          {#if loadState === "loading"}
            <StateLoading label={text.loading} />
          {:else if serverFailed}
            <ServerRecovery retry={() => void load()} />
          {:else if loadState === "unavailable"}
            <p>{text.installed}</p>
          {:else if loadState === "error"}
            <StateNotice kind="failed" title={text.failed} announce="status">
              {#snippet actions()}
                <button type="button" class="job-button" onclick={() => load()}>{text.retry}</button>
              {/snippet}
            </StateNotice>
          {:else if parsed.personSlug && !resolved.selection}
            <StateEmpty
              title={resolved.personAmbiguous
                ? text.linkAmbiguous
                : truncated
                  ? message("next.library.limit.notListed")
                  : text.personUnavailable}
            >
              {#snippet actions()}<a class="back" href="/next/">{text.allPeople}</a>{/snippet}
            </StateEmpty>
          {:else if parsed.fileRoute && !resolved.file}
            <StateEmpty
              title={resolved.fileAmbiguous
                ? text.linkAmbiguous
                : truncated
                  ? message("next.library.limit.notListed")
                  : message("next.fileDetail.unavailable")}
            >
              {#snippet actions()}
                <a class="back" href={resolved.filePerson ? personHref(resolved.filePerson) : "/next/"}>
                  {resolved.filePerson ? resolved.filePerson.name : text.library}
                </a>
              {/snippet}
            </StateEmpty>
          {:else}
            {#if resolved.file}
              {@const activeFile = resolved.file}
              {#key activeFile.id}
                <LazyView
                  loader={FileDetailPageRoute}
                  loadingLabel={message("next.shell.loadingFile")}
                  failureTitle={message("next.shell.fileFailed")}
                >
                  {#snippet children(FileDetailPage)}
                    <FileDetailPage
                      file={activeFile}
                      person={resolved.filePerson}
                      {unassigned}
                      inventory={files}
                      {jobs}
                      api={installed ? jobsApi : undefined}
                      {review}
                      libraryEdit={canEdit ? { version, open: openEditor, changed: edited } : undefined}
                      refreshLibrary={canEdit ? () => void load(false) : undefined}
                      onSubmitted={watchLibraryJob}
                      {installed}
                      {historyRevision}
                      libraryManage={canEdit && version ? { version, edited, reload: refreshLibrary } : undefined}
                      openViewer={installed && !remote ? openViewer : undefined}
                    />
                  {/snippet}
                </LazyView>
              {/key}
            {:else if resolved.selection}
              {@const person = resolved.selection}
              {@const work = rail.byPerson.get(person.id)}
              <LazyView
                loader={PersonPageRoute}
                loadingLabel={message("next.shell.loadingPerson")}
                failureTitle={message("next.shell.personFailed")}
              >
                {#snippet children(PersonPage)}
                  <PersonPage
                    {person}
                    inventory={files}
                    {jobs}
                    work={work && { ...work, progress: jobs.progress(work) }}
                    api={installed ? jobsApi : undefined}
                    {review}
                    libraryEdit={canEdit ? { version, open: openEditor, changed: edited } : undefined}
                    refreshLibrary={canEdit ? () => void load(false) : undefined}
                    onSubmitted={watchLibraryJob}
                    {installed}
                    {historyRevision}
                    {quickFix}
                    libraryManage={canEdit && version ? { version, edited, reload: refreshLibrary } : undefined}
                    openViewer={installed && !remote ? openViewer : undefined}
                  />
                {/snippet}
              </LazyView>
            {:else}
              <LibraryPage
                people={orderedPeople}
                {unassigned}
                {unlisted}
                {files}
                jobs={jobs.jobs}
                api={installed ? jobsApi : undefined}
                onSubmitted={watchLibraryJob}
                refreshLibrary={canEdit ? () => void load(false) : undefined}
                {rail}
                jobProgress={jobs.progress}
                {progress}
                {review}
                {disks}
                {disksStale}
                {installed}
                {historyRevision}
                canAdd={canEdit}
                {quickFix}
                {batch}
                openViewer={installed && !remote ? openViewer : undefined}
                unlist={canEdit ? unlist : undefined}
                restore={canEdit ? (file: GenomeFile) => openEditor({ kind: "file", file, listed: true }) : undefined}
                createPerson={canEdit ? () => openEditor({ kind: "new_person" }) : undefined}
                disconnected={jobs.disconnected}
              />
            {/if}
            {#if editor}
              <LazyView loader={LibraryDialogView}>
                {#snippet fallback()}{/snippet}
                {#snippet failed()}
                  {#await Promise.resolve().then(() => {
                    dismissEditor();
                    feedback = message("next.libraryMeta.editorOpenFailed");
                  })}{/await}
                {/snippet}
                {#snippet children(LibraryDialog)}
                  {#if editor}
                    <LibraryDialog
                      {...editor}
                      people={orderedPeople}
                      cancel={dismissEditor}
                      reload={refreshLibrary}
                      saved={edited}
                    />
                  {/if}
                {/snippet}
              </LazyView>
            {/if}
          {/if}
        {/if}
      </div>
      {#if liveFixes}
        <LazyView loader={FixReviewView} loadingLabel={text.loading} dismiss={() => (fixes = undefined)}>
          {#snippet children(FixReview)}
            {#if liveFixes}
              <FixReview
                files={liveFixes}
                canEdit={installed && canEdit}
                api={installed ? jobsApi : undefined}
                close={() => (fixes = undefined)}
                submitted={watchLibraryJob}
                unlist={canEdit ? unlist : undefined}
                owner={(id) => people.find((person) => person.files.some((file) => file.id === id))}
                failure={repairFailure}
                reserved={batch.isReserved}
                checked={() => void load(false)}
              />
            {/if}
          {/snippet}
        </LazyView>
      {/if}
      {#if batchReview.plan}
        <LazyView loader={BatchSheetView} loadingLabel={text.loading} dismiss={() => void batchReview.close()}>
          {#snippet children(BatchSheet)}
            {#if batchReview.plan}
              <BatchSheet
                plan={batchReview.plan}
                {unassigned}
                {people}
                close={batchReview.close}
                submit={batchReview.submit}
              />
            {/if}
          {/snippet}
        </LazyView>
      {/if}
    </main>
  {/snippet}
</Shell>
{#if aboutOpen}
  <LazyView loader={AboutDialogView}>
    {#snippet fallback()}{/snippet}
    {#snippet failed()}{#await Promise.resolve().then(() => (aboutOpen = false))}{/await}{/snippet}
    {#snippet children(AboutDialog)}
      <AboutDialog
        {demo}
        settings={desktopSettings}
        update={updates.visible}
        checkUpdate={updates.checkManual}
        refresh={patchDesktop}
        close={() => (aboutOpen = false)}
      />
    {/snippet}
  </LazyView>
{/if}
