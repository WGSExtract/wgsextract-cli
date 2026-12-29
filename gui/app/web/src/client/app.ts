import { allControls, configEditorControls, initialCheckedOptions, initialConfigValues, initialFieldValues } from "../../../shared/rendering.js";
import { api, setWorkspaceMoveRevision } from "./api.js";
import { escapeAttribute, escapeHTML } from "./dom.js";
import { normalizeColorTheme, normalizeIconSet } from "./icons.js";
import { errorMessage, renderIcon } from "./model.js";
import { effectiveWebUIFont, shouldRenderInPageBundleLoader } from "./platform.js";
import { holdRendersDuringPresses, scheduleRender, setRender } from "./rerender.js";
import { captureFocus, restoreFocus } from "./focus-state.js";
import { captureKeyedScrollStates, captureScrollState, restoreKeyedScrollStates, restoreScrollState, type ScrollSnapshot } from "./scroll-state.js";
import { runSetup } from "./operations-setup.js";
import { clearBundleSwitchingUI, completeBundleInstall, isBundleSwitching, syncBundleSwitchingUI, waitForSectionSaves } from "./operations-state.js";
import { runAction } from "./operations-actions.js";
import { beginActionPrecheckRender, beginActionStatusRender, clearActionPrecheckCache, clearStorageSummaryCache, endActionPrecheckRender, endActionStatusRender } from "./operations-data.js";
import { finishSplitterDrag, refreshSplitterSizes } from "./splitters.js";
import { state } from "./state.js";
import { displayedAppVersion } from "./view/app-version.js";
import { initializeTauriUpdater, syncNativeStrings } from "./tauri-updater.js";
import { desktopText } from "./desktop-text.js";
import { appendTerminal, discardPendingTerminalOutput, ensureMainTerminal, renderTerminalPane, restoreSessionTerminalState, saveSessionTerminalState, terminalTabs } from "./terminal.js";
import { applyUIModeTerminalVisibilityIfChanged } from "./terminal-visibility.js";
import { renderUpdatePopover } from "./view/update.js";
import { renderAlreadyRunDialog } from "./view/already-run.js";
import { renderPrerequisitesDialog } from "./view/prerequisites.js";
import { bindConfirmationFocus, renderConfirmationDialog } from "./view/confirmation.js";
import { renderPage, renderPagePreview } from "./view/page.js";
import { bindSetupPromptFocus, renderSetupGlobalStatusBar, renderSetupPromptDialog, setupHasNeverRun, setupPageID } from "./view/setup.js";
import { renderBundleHeader, renderNavigation, renderUIModeSwitch } from "./view/shell.js";
import { renderSelectionBadge } from "./view/selection-badge.js";
import { renderAboutDialog } from "./view/about.js";
import { revealPathInputEnds } from "./view/path-input.js";
import type { BundleManifest, ManifestResponse } from "../../../shared/types.js";
import { normalizeUIMode, visiblePages } from "../../../shared/ui-mode.js";
import { networkAllowed } from "../../../shared/network-settings.js";
import { bindNetworkSettings, showNetworkConsent, syncNetworkSettingsControls } from "./network-consent.js";
import { hideFloatingTooltip } from "./tooltips.js";
import { bindDiagnosticDocLinks } from "./diagnostic-doc-links.js";
import { bindActionEvents, setActionInvocations, type ActionInvocations } from "./action-invocations.js";
import { bindLibraryEvents } from "./library-events.js";
import { bindFieldEvents } from "./field-events.js";
import { bindNavigationEvents } from "./navigation-events.js";
import { bindTerminalEvents } from "./terminal-events.js";
import { bindUpdateEvents } from "./update-events.js";
import { bindWorkspaceLocationControls } from "./workspace-location.js";
import { bindResultEvents } from "./result-events.js";
import { mountBuildBanner } from "./build-banner.js";
const app: HTMLElement = (() => {
    const el = document.querySelector<HTMLElement>("#app");
    if (!el) {
        throw new Error("Missing required root element: `#app`");
    }
    return el;
})();
let bindEventsModulePromise: Promise<typeof import("./events.js")> | null = null;
let renderSerial = 0;
let bootstrapSerial = 0;
let initialLaunch = true;
// Declared before the top-level await below: bootstrap() reaches installDevReload().
let devReloadInstalled = false;
setRender(render);
holdRendersDuringPresses(app);
bindDiagnosticDocLinks(app);
bindActionEvents(app, ({ action, context, reference }, opener) => {
    void runAction(action, context, reference, { opener });
});
bindLibraryEvents(app);
bindFieldEvents(app);
bindNavigationEvents(app, bootstrap);
bindTerminalEvents(app);
bindUpdateEvents(app);
bindNetworkSettings(app);
bindWorkspaceLocationControls(app);
bindResultEvents(app);
window.addEventListener("wgsextract-gui-show-about", () => {
    state.aboutDialogVisible = true;
    scheduleRender(() => app.querySelector<HTMLElement>("[data-about-dialog]")?.focus());
});
window.addEventListener("resize", () => {
    refreshSplitterSizes(app);
    revealPathInputEnds(app);
});
window.addEventListener("unhandledrejection", (event) => {
    console.error("Unhandled desktop UI rejection:", event.reason);
    event.preventDefault();
});
window.addEventListener("error", (event) => {
    console.error("Unhandled desktop UI error:", event.error ?? event.message);
    event.preventDefault();
});
const initialDevReloadId = document.querySelector<HTMLMetaElement>('meta[name="gfc-dev-reload"]')?.content;
if (initialDevReloadId) {
    installDevReload(initialDevReloadId);
}
mountBuildBanner();
await bootstrap();
async function bootstrap(locale?: string): Promise<boolean> {
    const serial = ++bootstrapSerial;
    try {
        await waitForSectionSaves();
        if (serial !== bootstrapSerial) return false;
        const bundle = await api<ManifestResponse>(`/api/manifest${locale ? `?locale=${encodeURIComponent(locale)}` : ""}`, { bundleGeneration: null });
        if (serial !== bootstrapSerial) return false;
        clearActionPrecheckCache();
        clearStorageSummaryCache();
        setWorkspaceMoveRevision(bundle.workspaceMoveRevision);
        state.setupRevision = bundle.setupRevision ?? 0;
        state.bundleGeneration = bundle.bundleGeneration ?? 0;
        state.manifest = bundle.manifest;
        state.uiPreference = bundle.uiPreference;
        state.iconMap = bundle.iconMap ?? {};
        state.labels = bundle.labels;
        void syncNativeStrings().catch((error: unknown) => console.error("Could not localize native menus:", error));
        state.localizationCode = bundle.localizationCode;
        state.localizationOptions = bundle.localizationOptions;
        state.usingSystemDefaultLocale = Boolean(bundle.usingSystemDefaultLocale);
        state.iconSet = normalizeIconSet(bundle.bundleState?.iconSet);
        state.colorTheme = normalizeColorTheme(bundle.bundleState?.colorTheme);
        state.webUIFont = bundle.bundleState?.webUIFont === "sfPro" ? "sfPro" : "system";
        state.uiMode = normalizeUIMode(bundle.bundleState?.uiMode);
        state.networkSettings = bundle.networkSettings;
        // At launch, or when a loaded bundle changes the mode; a reload in the same mode (a language change, say) keeps the pane as it was.
        applyUIModeTerminalVisibilityIfChanged();
        state.setupRun = bundle.bundleState?.setupRun ?? null;
        state.cliRuntimeReady = bundle.cliRuntimeReady === true;
        state.cliRuntimeError = bundle.cliRuntimeError;
        state.cliRuntimeErrorCode = bundle.cliRuntimeErrorCode;
        state.appVersion = bundle.appVersion ?? "";
        state.appVersionDev = bundle.appVersionDev === true;
        state.workspaceLocation = bundle.workspaceLocation ?? null;
        state.exitCodeReference = new Map((bundle.manifest.exitCodeReference ?? []).map((entry) => [Number(entry.code), entry]));
        const workspaceChanged = state.bundleRootPath !== bundle.bundleRootPath;
        state.bundleRootPath = bundle.bundleRootPath;
        state.usersWorkspacePath = bundle.usersWorkspacePath ?? "";
        state.cloudStorageAliases = bundle.cloudStorageAliases ?? null;
        state.sourceRootPath = bundle.sourceRootPath;
        state.lastResultDocumentPaths = bundle.lastResultDocumentPaths ?? {};
        const previousJobIDs = new Set(state.savedJobHistory.map((job) => job.id));
        state.savedJobHistory = (bundle.bundleState?.jobHistory ?? []).filter((job) =>
            workspaceChanged || !state.activePageID || previousJobIDs.has(job.id));
        ensureMainTerminal();
        restoreSessionTerminalState();
        if (typeof globalThis.window?.addEventListener === "function") {
            globalThis.window.removeEventListener("pagehide", saveSessionTerminalState);
            globalThis.window.addEventListener("pagehide", saveSessionTerminalState);
        }
        if (bundle.stateWarning) {
            appendTerminal("error", desktopText("desktop.savedStateReset"), bundle.stateWarning);
        }
        if (bundle.configWarnings?.length) {
            appendTerminal("config", state.labels.settingsFileLabel, bundle.configWarnings.join("\n"));
        }
        state.activePageID = validPageID(bundle.bundleState?.selectedPageID, bundle.manifest) ?? state.activePageID ?? bundle.manifest.pages[0]?.id;
        if (new URLSearchParams(location.search).get("setup") === "1") {
            state.activePageID = setupPageID();
            state.setupExpanded = true;
            const url = new URL(location.href);
            url.searchParams.delete("setup");
            history.replaceState(null, "", url);
        }
        state.sectionExpansion = bundle.bundleState?.sectionExpansion ?? {};
        state.fieldValues = bundle.fieldValues ?? initialFieldValues(bundle.manifest);
        state.autoFilledFieldIDs = new Set(bundle.bundleState?.autoFilledFieldIDs);
        const fieldControlIDs = new Set(Object.keys(initialFieldValues(bundle.manifest)));
        state.checkedOptions = Object.fromEntries(
            Object.entries(bundle.checkedOptions ?? {})
                .filter(([key]) => !fieldControlIDs.has(key))
                .map(([key, value]) => [key, new Set(Array.isArray(value) ? value : [])]),
        );
        for (const [key, value] of Object.entries(initialCheckedOptions(bundle.manifest))) {
            state.checkedOptions[key] ??= value as Set<string>;
        }
        for (const control of allControls(bundle.manifest)) {
            if (control.kind !== "checkboxGroup") continue;
            const locked = (control.options ?? []).filter((option) => option.locked === true).map((option) => option.id);
            if (locked.length === 0) continue;
            state.checkedOptions[control.id] ??= new Set();
            for (const id of locked) {
                state.checkedOptions[control.id]!.add(id);
            }
        }
        state.configValues = bundle.configValues ?? initialConfigValues(bundle.manifest);
        state.configFilePaths =
            bundle.configFilePaths ??
                Object.fromEntries(configEditorControls(bundle.manifest)
                    .flatMap((control) => control.configFile ? [[control.id, control.configFile.path]] : []));
        const mayStartSetup = networkAllowed(state.networkSettings, "startup-setup");
        const shouldAutoRunSetup = initialLaunch && Boolean(bundle.autoRunSetup) && mayStartSetup && setupHasNeverRun();
        if (shouldAutoRunSetup) {
            state.setupPromptVisible = false;
            state.setupPromptDismissed = true;
            state.activePageID = setupPageID();
        }
        else {
            state.setupPromptVisible = mayStartSetup && setupHasNeverRun() && !state.setupPromptDismissed;
        }
        completeBundleInstall();
        render();
        initializeTauriUpdater(initialLaunch && state.networkSettings.consent !== "pending");
        initialLaunch = false;
        if (state.networkSettings.consent === "pending") showNetworkConsent(onNetworkChoice);
        if (bundle.devReload) {
            installDevReload(bundle.devReloadId);
        }
        if (shouldAutoRunSetup) {
            void runStartupSetup(true);
        }
        return true;
    }
    catch (error) {
        if (serial !== bootstrapSerial) return false;
        renderError(error);
        return false;
    }
}
function onNetworkChoice(acceptedHere: boolean) {
    state.setupPromptDismissed = true;
    state.activePageID = setupPageID();
    render();
    if (!acceptedHere) {
        const picker = app.querySelector<HTMLElement>("[data-network-setting='mode']");
        picker?.focus();
        picker?.scrollIntoView({ block: "center" });
        return;
    }
    initializeTauriUpdater();
    if (setupHasNeverRun()) {
        void runStartupSetup(true);
    }
}
async function runStartupSetup(automatic: boolean) {
    try {
        await runSetup(automatic);
    } catch (error) {
        console.error("auto-run setup failed", error);
    }
}
function validPageID(pageID: string | undefined | null, manifest: BundleManifest) {
    return pageID && manifest.pages.some((page) => page.id === pageID) ? pageID : undefined;
}
function render() {
    if (isBundleSwitching()) {
        return;
    }
    const serial = ++renderSerial;
    discardPendingTerminalOutput();
    const focus = captureFocus(app);
    const scrollSnapshot = captureRenderScrollSnapshot();
    updateDocumentMetadata();
    document.documentElement.lang = state.localizationCode || "en";
    document.documentElement.dir = state.labels.layoutDirection || "ltr";
    applyDocumentPreferences();
    const manifest = state.manifest;
    if (!manifest) {
        renderError(new Error(desktopText("desktop.manifestMissing")));
        return;
    }
    // A page Basic hides opens the first page Basic shows instead.
    const pages = visiblePages(manifest, state.uiMode);
    const activePage = pages.find((page) => page.id === state.activePageID) ?? pages[0];
    state.activePageID = activePage?.id ?? "";
    app.classList.toggle("terminal-hidden", !state.isTerminalVisible);
    app.classList.toggle("sidebar-hidden", !state.isSidebarVisible);
    const showBundleLoader = shouldRenderInPageBundleLoader(manifest.hideBundleLoader);
    app.classList.toggle("bundle-action-visible", showBundleLoader);
    const activeTerminalID = activeTerminalEntryID();
    hideFloatingTooltip();
    const invocations: ActionInvocations = new Map();
    beginActionPrecheckRender();
    beginActionStatusRender();
    try {
        const pageHTML = activePage
            ? networkAllowed(state.networkSettings, "explicit") ? renderPage(activePage, invocations) : renderPagePreview(activePage)
            : "";
        const pagePromptsSetup = pageHTML.includes("data-page-setup-required") || pageHTML.includes("data-run-setup");
        const globalSetupBanner = renderSetupGlobalStatusBar(pagePromptsSetup);
        app.classList.toggle("setup-needed", Boolean(globalSetupBanner));
        app.innerHTML = `
    ${state.isSidebarVisible
        ? `<aside class="sidebar">
      <button type="button" class="sidebar-toggle sidebar-toggle-inside" data-sidebar-toggle title="${escapeAttribute(sidebarToggleTitle())}" aria-label="${escapeAttribute(sidebarToggleTitle())}">${renderIcon("sidebar.left", undefined, "◀")}</button>
      ${renderBundleHeader()}
      ${renderSelectionBadge()}
      ${renderUIModeSwitch()}
      <nav class="page-nav" aria-label="${escapeAttribute(desktopText("desktop.pages"))}">${renderNavigation()}</nav>
    </aside>
    <div class="sidebar-resizer" data-sidebar-resizer role="separator" aria-orientation="vertical" aria-label="${escapeAttribute(desktopText("desktop.resizeSidebar"))}" tabindex="0"></div>`
        : ""}
    <div class="detail-shell">
      ${showBundleLoader ? renderBundleActionBar() : ""}
      ${renderBundleStateStaleBanner()}
      ${globalSetupBanner}
      <main class="page-panel" data-page-panel-id="${escapeAttribute(activePage?.id ?? "")}">${pageHTML}</main>
      ${state.isTerminalVisible ? `<div class="terminal-resizer" data-terminal-resizer role="separator" aria-orientation="horizontal" aria-label="${escapeAttribute(desktopText("desktop.resizeTerminal"))}" tabindex="0"></div>` : ""}
      ${renderTerminalPane()}
    </div>
    ${state.isSidebarVisible ? "" : `<button type="button" class="sidebar-toggle sidebar-toggle-floating" data-sidebar-toggle title="${escapeAttribute(sidebarToggleTitle())}" aria-label="${escapeAttribute(sidebarToggleTitle())}">${renderIcon("sidebar.left", undefined, "▶")}</button>`}
    ${renderUpdatePopover()}
    ${state.pendingConfirmation ? renderConfirmationDialog() : ""}
    ${renderAlreadyRunDialog()}
    ${renderPrerequisitesDialog()}
    ${renderSetupPromptDialog()}
    ${state.aboutDialogVisible ? renderAboutDialog() : ""}
  `;
        setActionInvocations(app, invocations);
    } finally {
        endActionPrecheckRender();
        endActionStatusRender();
    }
    refreshSplitterSizes(app);
    restoreRenderScrollSnapshot(scrollSnapshot, activePage?.id, activeTerminalID);
    restoreFocus(app, focus);
    bindConfirmationFocus(app);
    bindSetupPromptFocus(app, focus);
    revealPathInputEnds(app);
    syncNetworkSettingsControls(app);
    app.dataset.state = "ready";
    syncBundleSwitchingUI();
    window.dispatchEvent(new Event("wgsextract-gui-rendered"));
    bindEventsAfterFirstPaint(serial);
}
function renderBundleStateStaleBanner() {
    if (!state.bundleStateStale) {
        return "";
    }
    return `
      <div class="bundle-stale-banner" role="alert" data-bundle-stale-banner>
        <span class="setup-global-icon" aria-hidden="true">⚠</span>
        <span>${escapeHTML(errorMessage("bundleStateStale"))}</span>
      </div>
    `;
}
function renderBundleActionBar() {
    return `
      <div class="bundle-action-bar">
        <button type="button" data-load-bundle>${escapeHTML(desktopText("desktop.menu.loadBundle"))}</button>
      </div>
    `;
}
type RenderScrollSnapshot = {
    windowX: number;
    windowY: number;
    page: ScrollSnapshot | null;
    terminal: ScrollSnapshot | null;
    keyed: ScrollSnapshot[];
};
function captureRenderScrollSnapshot(): RenderScrollSnapshot {
    const pagePanel = app.querySelector<HTMLElement>(".page-panel");
    const terminalLog = app.querySelector<HTMLElement>(".terminal-log");
    return {
        windowX: window.scrollX ?? 0,
        windowY: window.scrollY ?? 0,
        page: captureScrollState(pagePanel, pagePanel?.dataset.pagePanelId),
        terminal: captureScrollState(terminalLog, terminalLog?.dataset.terminalLogId),
        keyed: captureKeyedScrollStates<HTMLElement>(app),
    };
}
function restoreRenderScrollSnapshot(snapshot: RenderScrollSnapshot, activePageID: string | undefined, activeTerminalID: string | undefined) {
    const restoredPage = restoreScrollState(app.querySelector<HTMLElement>(".page-panel"), snapshot.page, activePageID);
    restoreScrollState(app.querySelector<HTMLElement>(".terminal-log"), snapshot.terminal, activeTerminalID);
    // Before focus is restored, so a focused row button inside a scrolled table is back in view.
    restoreKeyedScrollStates<HTMLElement>(app, snapshot.keyed);
    if (restoredPage && typeof window.scrollTo === "function") {
        window.scrollTo(snapshot.windowX, snapshot.windowY);
    }
}
function activeTerminalEntryID() {
    const tabs = terminalTabs();
    return (tabs[state.activeTerminalIndex] ?? tabs[0])?.id;
}
function sidebarToggleTitle() {
    return state.isSidebarVisible ? state.labels.sidebarHideLabel ?? "Hide Sidebar" : state.labels.sidebarShowLabel ?? "Show Sidebar";
}
function updateDocumentMetadata() {
    document.title = appWindowTitle();
    let favicon = document.querySelector<HTMLLinkElement>("link[data-bundle-favicon]");
    if (!favicon) {
        favicon = document.createElement("link");
        favicon.rel = "icon";
        favicon.sizes = "any";
        favicon.type = "image/x-icon";
        favicon.dataset.bundleFavicon = "";
        document.head.append(favicon);
    }
    const version = encodeURIComponent(state.manifest?.id || "bundle");
    favicon.href = `/favicon.ico?bundle=${version}`;
}
function appWindowTitle() {
    const appName = "WGS Extract GUI";
    const bundleName = String(state.manifest?.displayName ?? "").trim();
    const appVersion = displayedAppVersion();
    const baseTitle = bundleName ? `${bundleName} - ${appName}` : appName;
    return appVersion ? `${baseTitle} ${appVersion}` : baseTitle;
}
function applyDocumentPreferences() {
    document.documentElement.dataset.iconSet = state.iconSet;
    document.documentElement.dataset.uiMode = state.uiMode;
    if (state.colorTheme === "light" || state.colorTheme === "dark") {
        document.documentElement.dataset.theme = state.colorTheme;
        document.documentElement.style.colorScheme = state.colorTheme;
    }
    else {
        delete document.documentElement.dataset.theme;
        document.documentElement.style.colorScheme = "light dark";
    }
    document.documentElement.dataset.font = effectiveWebUIFont(state.webUIFont);
}
function renderError(error: unknown) {
    hideFloatingTooltip();
    finishSplitterDrag();
    setActionInvocations(app);
    clearBundleSwitchingUI();
    const message = errorMessage(error);
    app.dataset.state = "error";
    app.innerHTML = `<main class="loading-screen"><h1>${escapeHTML(state.labels.loadWebUITitle ?? "Could not load Web UI")}</h1><p class="inline-error">${escapeHTML(message)}</p></main>`;
    syncNetworkSettingsControls(app);
}
function installDevReload(instanceId?: string) {
    if (devReloadInstalled || typeof EventSource === "undefined") {
        return;
    }
    devReloadInstalled = true;
    const events = new EventSource("/dev/reload");
    let connected = false;
    events.addEventListener("reload", () => window.location.reload());
    // EventSource reconnects after the dev server restarts; the new server has a new API token,
    // so reload to pick it up rather than failing every request with 401. Also reload if the server
    // already restarted between loading the page and connecting to /dev/reload.
    events.addEventListener("ready", (event) => {
        const serverInstanceId = event instanceof MessageEvent ? String(event.data ?? "") : "";
        if (connected || (instanceId && serverInstanceId && serverInstanceId !== instanceId)) {
            window.location.reload();
        }
        connected = true;
    });
}
function bindEventsAfterFirstPaint(serial: number) {
    requestAnimationFrame(() => {
        if (serial !== renderSerial) {
            return;
        }
        bindEventsModulePromise ??= import("./events.js");
        bindEventsModulePromise
            .then(({ bindRenderedEvents }) => {
                if (serial === renderSerial) bindRenderedEvents(app);
            })
            .catch((error) => {
                if (serial === renderSerial) renderError(error);
            });
    });
}
