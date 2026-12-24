import type { UpdateState, WebUIState } from "../../../shared/types.js";

export function createInitialState(): WebUIState {
    const appMetadata = window as Window & {
        WGSEXTRACT_GUI_APPLICATION_NAME?: string;
        WGSEXTRACT_GUI_APPLICATION_VERSION?: string;
        WGSEXTRACT_GUI_AUTO_UPDATE?: boolean;
        WGSEXTRACT_GUI_AUTO_ACCEPT_UPDATE?: boolean;
        WGSEXTRACT_GUI_AUTO_UPDATE_DELAY_SECONDS?: number;
        WGSEXTRACT_GUI_AUTO_UPDATE_ACTION_DELAY_SECONDS?: number;
    };
    return {
        manifest: null,
        applicationName: appMetadata.WGSEXTRACT_GUI_APPLICATION_NAME ?? "",
        applicationVersion: appMetadata.WGSEXTRACT_GUI_APPLICATION_VERSION ?? "",
        autoUpdate: Boolean(appMetadata.WGSEXTRACT_GUI_AUTO_UPDATE),
        autoAcceptUpdate: Boolean(appMetadata.WGSEXTRACT_GUI_AUTO_ACCEPT_UPDATE),
        autoUpdateDelaySeconds: Number(appMetadata.WGSEXTRACT_GUI_AUTO_UPDATE_DELAY_SECONDS) || 0,
        autoUpdateActionDelaySeconds: Number(appMetadata.WGSEXTRACT_GUI_AUTO_UPDATE_ACTION_DELAY_SECONDS) || 0,
        update: createInitialUpdateState(),
        iconMap: {},
        labels: {},
        localizationCode: "",
        localizationOptions: [],
        usingSystemDefaultLocale: true,
        iconSet: "platform",
        colorTheme: "system",
        webUIFont: "system",
        uiMode: "basic",
        networkSettings: { consent: "pending", allowUpdateChecks: false, mode: "automatic", detectedCost: "unknown" },
        bundleRootPath: "",
        usersWorkspacePath: "",
        cloudStorageAliases: null,
        lastResultDocumentPaths: {},
        sourceRootPath: "",
        appVersion: "",
        appVersionDev: false,
        workspaceLocation: null,
        storageSummary: null,
        storageSummaryKey: "",
        loadingStorageSummary: false,
        storageSummaryRequested: false,
        setupRevision: 0,
        bundleGeneration: 0,
        bundleStateStale: false,
        workspaceLocationDraft: null,
        workspaceMove: null,
        activePageID: "",
        fieldValues: {},
        checkedOptions: {},
        configValues: {},
        configFilePaths: {},
        dataSourcePayloads: new Map(),
        staleDataSourcePayloads: new Map(),
        dataSourceErrors: new Map(),
        loadingDataSources: new Set(),
        toggledSections: new Set(),
        sectionExpansion: {},
        autoFilledFieldIDs: new Set(),
        autoExpandedSections: new Set(),
        libraryFilters: new Map(),
        libraryHideRows: new Map(),
        librarySorts: new Map(),
        setupExpanded: null,
        fileStateValues: new Map(),
        loadingFileStates: new Set(),
        actionPrechecks: new Map(),
        actionPrecheckErrors: new Map(),
        actionResultNotices: new Map(),
        loadingActionPrechecks: new Set(),
        exitCodeReference: new Map(),
        setupRun: null,
        cliRuntimeReady: false,
        setupPreflight: null,
        setupPreflightError: "",
        setupPreflightKey: "",
        loadingSetupPreflight: false,
        setupPromptVisible: false,
        setupPromptDismissed: false,
        terminalCopyFeedback: false,
        terminalEntries: [],
        jobHistory: [],
        savedJobHistory: [],
        checkedJobs: new Set<string>(),
        activeTerminalIndex: 0,
        aboutDialogVisible: false,
        // Basic starts collapsed; loading the bundle applies the saved Advanced choice (see terminal-visibility.ts).
        isTerminalVisible: false,
        isSidebarVisible: globalThis.localStorage?.getItem("wgsextractGui.sidebarVisible") !== "false",
        pendingConfirmation: null,
        pendingPrerequisites: null,
        pendingAlreadyRun: null,
        checkingPrerequisites: false,
        sidebarWidth: Number(globalThis.localStorage?.getItem("wgsextractGui.sidebarWidth")) || 220,
        terminalHeight: Number(globalThis.localStorage?.getItem("wgsextractGui.terminalHeight")) ||
            Math.round((globalThis.window?.innerHeight || 900) * 0.2),
    };
}

function createInitialUpdateState(): UpdateState {
    return {
        supported: false,
        checked: false,
        popoverVisible: false,
        status: "idle",
        currentVersion: "",
        availableVersion: "",
        updateRid: null,
        bytesRid: null,
        downloadedBytes: 0,
        contentLength: null,
        percent: null,
        errorDetail: "",
        body: "",
        rights: "allowed",
    };
}

export const state: WebUIState = createInitialState();
