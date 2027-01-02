import type { IconMap } from "./icon-map.js";
import type { JobSummary } from "./job-history.js";
import type { Labels, LocalizedOption } from "./label-types.js";
import type { ActionSpec, BundleManifest, ControlOption, ExitCodeReference, MissingPrerequisite, RowSpec } from "./manifest-types.js";
import type { ResultDocument, ResultNotice } from "./result-document.js";
import type { UIMode } from "./ui-mode.js";
import type { LooseRecord, StringMap, ValueMap } from "./value-types.js";

export interface CommandContext {
    setupReady?: boolean;
    uiMode?: UIMode;
    fieldValues?: ValueMap;
    checkedOptions?: StringMap;
    configValues?: ValueMap;
    rowValues?: ValueMap;
    fileStateValues?: ValueMap;
    placeholderLabels?: Labels;
    multiPathControls?: string[];
    bundleRootPath?: string;
    usersWorkspacePath?: string;
    homePath?: string;
    lastResultDocumentPaths?: LastResultDocumentPaths;
    [key: string]: unknown;
}

/** Saved copies of the result documents of the last action, and the last failed action, run in the app. */
export interface LastResultDocumentPaths {
    last?: string;
    lastFailed?: string;
}

export interface ProcessRunOptions {
    cwd?: string;
    env?: Record<string, string | undefined>;
    elevatedEnv?: Record<string, string | undefined>;
    requiresAdmin?: boolean;
    /**
     * Let a program that opens its own window show it. Without this a Windows child starts with SW_HIDE, which
     * hides console windows but also the window a GUI program such as Explorer opens.
     */
    showWindow?: boolean;
    signal?: AbortSignal;
    timeoutMs?: number;
    maxOutputBytes?: number;
    maxErrorBytes?: number;
    onStdout?: (text: string) => void | Promise<void>;
    onStderr?: (text: string) => void | Promise<void>;
    /** Called after requested termination, once tree shutdown and child exit are observed. */
    onTerminated?: () => void;
}

export type ProcessResult = {
    exitCode: number | null;
    signal?: string | null;
    stdout: string;
    stderr: string;
    stdoutTruncated?: boolean;
    stderrTruncated?: boolean;
};

export type ProcessRun = Promise<ProcessResult> & {
    /** Resolves only once the spawned child process is confirmed to have exited (or failed before spawning). */
    exited?: Promise<void>;
    /** Retries tree termination after an earlier stop failure, when safe to do so. */
    terminate?: () => Promise<void>;
};

export type RunProcess = (
    executable: string,
    args: string[],
    options: ProcessRunOptions,
) => ProcessRun;

/** A table's column sort: the column clicked, ascending on the first click and reversed on each click after. */
export type LibrarySort = { column: string; descending: boolean };

export interface UpdateState {
    supported: boolean;
    checked: boolean;
    popoverVisible: boolean;
    status: string;
    failure?: "check" | "download" | "install";
    currentVersion: string;
    availableVersion: string;
    updateRid: number | null;
    bytesRid: number | null;
    downloadedBytes: number;
    contentLength: number | null;
    percent: number | null;
    errorDetail: string;
    body: string;
    /** What installing an update over this copy takes (app_update/install_rights.rs). */
    rights: UpdateRights;
}

/** allowed: the user can install it; needsElevation: Windows asks an administrator to allow it; needsAdministrator: only
 * an administrator can install it, as the app is installed for every user. */
export type UpdateRights = "allowed" | "needsElevation" | "needsAdministrator";

export interface DataSourcePayload {
    values?: ValueMap;
    displayPaths?: StringMap;
    options?: ControlOption[];
    rows?: RowSpec[];
    items?: Array<LooseRecord>;
    rowActions?: ActionSpec[];
    actions?: ActionSpec[];
    [key: string]: unknown;
}

export interface DataSourceError {
    code: "setup-required" | "command-unavailable" | "load-failed";
    details: string;
}

export interface PrecheckResult {
    severity?: string;
    message?: string;
    [key: string]: unknown;
}

export interface SetupStepResult {
    id: string;
    status?: string;
    exitCode?: number | null;
    stdout?: string;
    stderr?: string;
    durationMs?: number;
    [key: string]: unknown;
}

export interface SetupRun {
    status?: string;
    results?: SetupStepResult[];
    currentStepID?: string | null;
    currentStepStartedAt?: string | null;
    currentStepElapsedMs?: number;
    error?: string;
    completedAt?: string;
    [key: string]: unknown;
}

export interface BundleStateSnapshot {
    selectedPageID?: string | null;
    sectionExpansion?: Record<string, boolean>;
    autoFilledFieldIDs?: string[];
    iconSet?: unknown;
    colorTheme?: unknown;
    webUIFont?: unknown;
    uiMode?: unknown;
    setupRun?: SetupRun | null;
    jobHistory?: JobSummary[];
    [key: string]: unknown;
}

export interface ManifestResponse {
    manifest: BundleManifest;
    uiPreference?: "classic" | "next";
    devReload?: boolean;
    devReloadId?: string;
    stateWarning?: string;
    configWarnings?: string[];
    iconMap?: IconMap;
    labels: Labels;
    localizationCode: string;
    localizationOptions: LocalizedOption[];
    usingSystemDefaultLocale?: boolean;
    bundleState?: BundleStateSnapshot | null;
    /** The app-wide network settings (settings.json), not a bundle's saved state. */
    networkSettings: import("./network-settings.js").NetworkSettings;
    appVersion?: string;
    /** A development run: `appVersion` is the latest release's, and the run always counts as out of date. */
    appVersionDev?: boolean;
    workspaceLocation?: WorkspaceLocationInfo;
    workspaceMoveRevision?: string;
    setupRevision?: number;
    bundleGeneration?: number;
    cliRuntimeError?: string | undefined;
    cliRuntimeErrorCode?: string | undefined;
    cliRuntimeReady?: boolean;
    bundleRootPath: string;
    usersWorkspacePath?: string;
    cloudStorageAliases?: import("./storage-paths.js").CloudStorageAliases | null;
    sourceRootPath: string;
    lastResultDocumentPaths?: LastResultDocumentPaths;
    fieldValues?: ValueMap;
    checkedOptions?: Record<string, string[]>;
    configValues?: ValueMap;
    configFilePaths?: StringMap;
    autoRunSetup?: boolean;
}

export interface ConfigLoadResponse {
    path: string;
    values: ValueMap;
    warnings: string[];
}

export interface ConfigSaveResponse {
    path: string;
    keyCount: number;
}

export interface BrowseLocation {
    root: string;
    path: string;
}

export interface BrowsePickerEntry extends BrowseLocation {
    absolute: string;
    name: string;
    kind: string;
}

export interface BrowsePickerListing {
    entries: BrowsePickerEntry[];
    folder?: string;
    truncated: boolean;
}

export interface PathPickResponse {
    picker?: "browse" | "manual";
    cancelled?: boolean;
    path?: string;
    paths?: string[];
    canonicalPath?: string;
}

export interface FileStateResponse {
    values?: ValueMap;
}

export interface ActionStatus {
    alreadyRun?: boolean;
    finishedAt?: string;
    unavailableReason?: string;
}

export interface ActionStatusResponse {
    statuses?: Record<string, ActionStatus>;
}

export interface TerminalStatus {
    severity?: string;
    symbol?: string;
    title?: string;
    blurb?: string;
    detail?: string;
}

export interface TerminalEntry {
    id: string;
    kind: string;
    title: string;
    body: string;
    /** Set once old output has been dropped from `body` to cap scrollback. */
    truncated?: boolean;
    command?: string;
    status?: TerminalStatus;
    /** Waiting for the browser to have room for another stream. */
    waitingForStream?: boolean;
    /** Kept while submission is unconfirmed; null when the app has no recovery ID. */
    pendingJobID?: string | null;
    /** The accepted server job, retained until a terminal outcome is known. */
    serverJobID?: string;
    /** The action's result document, when its command printed one. */
    result?: ResultDocument;
    /** Opens the card only while its content still matches this result. */
    historyCardID?: string;
    /** The run's entry in the saved Run history, which Delete removes with it. */
    historyJobID?: string;
    /** When a job (an action or setup run) started, in epoch milliseconds. */
    startedAt?: number;
    /** The main input file a job ran on, shown in the Jobs list. */
    primaryFile?: string;
}

/** Identifies a section, control, or config setting in the loaded manifest. */
export interface ManifestLocation {
    pageID: string;
    sectionID: string;
    controlID?: string;
    settingID?: string;
}

/** Identifies an action by where it is declared; the server renders its command from the manifest. */
export interface ActionReference extends ManifestLocation {
    actionID: string;
}

export interface PendingConfirmation {
    reportMode?: "redacted" | "full";
    reportPreview?: { fields: string; local: string; shortened: boolean; logStatus: string };
    dismissOnly?: boolean;
    title: string;
    message?: string;
    requiredText?: string;
    prompt?: string;
    cancelButtonTitle?: string;
    confirmButtonTitle?: string;
    destructive?: boolean;
    iconName?: string;
    textIcon?: string;
    invocation?: { action: ActionSpec; reference: ActionReference; context: CommandContext };
    onConfirm: () => void | Promise<void>;
    input: string;
}

/** An action held back because data it needs isn't installed. */
export interface PendingPrerequisites {
    action: ActionSpec;
    reference: ActionReference;
    context: CommandContext;
    missing: MissingPrerequisite[];
    /** Set when the user said it was installed, or an install finished, and it still isn't. */
    stillMissing: boolean;
    /** Preserved from Force Run Again so Continue / Install and Continue still forces execution. */
    skipExistingCheck?: boolean;
    forceRerun?: boolean;
}

/** An output-only action held back because its permanent outputs are already newer than its inputs. */
export interface PendingAlreadyRun {
    action: ActionSpec;
    reference: ActionReference;
    context: CommandContext;
    outputs: string[];
    finishedAt?: string;
}

export interface StorageUsageEntry {
    path: string;
    bytes: number;
}
export interface StorageSummaryResponse {
    appData: StorageUsageEntry;
    runtime: StorageUsageEntry;
    workspace: StorageUsageEntry;
    totalBytes: number;
    folders: Record<string, StorageUsageEntry>;
}
export interface WebUIState {
    manifest: BundleManifest | null;
    uiPreference?: "classic" | "next" | undefined;
    savingUIPreference?: boolean;
    uiSwitchError?: "busy" | "detach" | "save" | undefined;
    applicationName: string;
    applicationVersion: string;
    autoUpdate: boolean;
    autoAcceptUpdate: boolean;
    autoUpdateDelaySeconds: number;
    autoUpdateActionDelaySeconds: number;
    update: UpdateState;
    iconMap: IconMap;
    labels: Labels;
    localizationCode: string;
    localizationOptions: LocalizedOption[];
    usingSystemDefaultLocale: boolean;
    iconSet: string;
    colorTheme: string;
    webUIFont: string;
    uiMode: UIMode;
    /** Network mode Off stops all network activity, including the update check at startup. */
    networkSettings: import("./network-settings.js").NetworkSettings;
    bundleRootPath: string;
    usersWorkspacePath: string;
    cloudStorageAliases: import("./storage-paths.js").CloudStorageAliases | null;
    homePath?: string;
    lastResultDocumentPaths: LastResultDocumentPaths;
    sourceRootPath: string;
    appVersion: string;
    appVersionDev: boolean;
    workspaceLocation: WorkspaceLocationInfo | null;
    storageSummary: StorageSummaryResponse | null;
    storageSummaryKey: string;
    loadingStorageSummary: boolean;
    /** Whether the user asked for Settings storage use this bundle session; sizing a large workspace is slow. */
    storageSummaryRequested: boolean;
    setupRevision: number;
    bundleGeneration: number;
    bundleStateStale: boolean;
    workspaceLocationDraft: string | null;
    /** A move of the users workspace (`folder` null for its default location) or, with `setting`, of one setting's folder. */
    workspaceMove: { folder: string | null; setting?: { controlID: string; key: string; from: string } | undefined; running: boolean; percent: number; remainingSource?: string } | null;
    activePageID: string;
    fieldValues: ValueMap;
    /** Dropdown fields whose saved value was selected by a data source, not the user. */
    autoFilledFieldIDs: Set<string>;
    checkedOptions: Record<string, Set<string>>;
    configValues: ValueMap;
    configFilePaths: StringMap;
    dataSourcePayloads: Map<string, DataSourcePayload>;
    staleDataSourcePayloads: Map<string, DataSourcePayload>;
    dataSourceErrors: Map<string, DataSourceError>;
    loadingDataSources: Set<string>;
    /** Collapsible sections the user opened or closed from their default, by "pageID/sectionID". */
    toggledSections: Set<string>;
    /** Explicit Advanced section choices, by "pageID/sectionID". */
    sectionExpansion: Record<string, boolean>;
    /** Sections automatically opened by filled inputs in this session. */
    autoExpandedSections: Set<string>;
    /** Keyword typed into a table's filter box, by "control:<id>". */
    libraryFilters: Map<string, string>;
    libraryHideRows: Map<string, boolean>;
    /** Each table's column sort, until Default Sort clears it. */
    librarySorts: Map<string, LibrarySort>;
    /** Per-table optional columns explicitly toggled visible by the user. */
    libraryVisibleColumns: Map<string, Set<string>>;
    /** Per-row inline option selections (e.g. aligner choice for a reference genome row). */
    libraryRowOptions: Map<string, Record<string, string>>;
    /** Active tab id for a tabbed library list, by "control:<id>". */
    libraryTabs: Map<string, string>;
    /** Expanded auto-grouped row keys in a grouped library list. */
    libraryExpandedGroups: Set<string>;
    /** The Settings page's Setup steps: shown (true), hidden (false), or null to hide them once setup has run. */
    setupExpanded: boolean | null;
    fileStateValues: Map<string, ValueMap>;
    loadingFileStates: Set<string>;
    actionStatuses: Map<string, ActionStatus>;
    loadingActionStatuses: Set<string>;
    actionPrechecks: Map<string, PrecheckResult>;
    actionPrecheckErrors: Map<string, string>;
    /** What the last run of an action (by actionReferenceKey) asks the user to fix. */
    actionResultNotices: Map<string, ResultNotice>;
    loadingActionPrechecks: Set<string>;
    exitCodeReference: Map<number, ExitCodeReference>;
    setupRun: SetupRun | null;
    cliRuntimeError?: string | undefined;
    cliRuntimeErrorCode?: string | undefined;
    cliRuntimeReady: boolean;
    setupPreflight: PrecheckResult | null;
    setupPreflightError: string;
    setupPreflightKey: string;
    loadingSetupPreflight: boolean;
    setupPromptVisible: boolean;
    setupPromptDismissed: boolean;
    terminalCopyFeedback: boolean;
    terminalEntries: TerminalEntry[];
    /** Every job run this session, oldest first, including ones whose tab was closed. */
    jobHistory: TerminalEntry[];
    /** Read-only summaries from before this window loaded the bundle. */
    savedJobHistory: JobSummary[];
    /** Jobs list rows checked for Delete: `live:<id>` for this session's jobs, `saved:<id>` for Run history. */
    checkedJobs: Set<string>;
    activeTerminalIndex: number;
    aboutDialogVisible: boolean;
    isTerminalVisible: boolean;
    isSidebarVisible: boolean;
    pendingConfirmation: PendingConfirmation | null;
    pendingPrerequisites: PendingPrerequisites | null;
    pendingAlreadyRun: PendingAlreadyRun | null;
    /** Set while an action's prerequisites are checked before it runs. */
    checkingPrerequisites: boolean;
    activeTerminalID?: string;
    sidebarWidth: number;
    terminalHeight: number;
    [key: string]: unknown;
}

/** Where {{usersWorkspace}} is, and where it goes by default. */
export interface WorkspaceLocationInfo {
    workspaceRoot: string;
    defaultRoot: string;
    usingDefault: boolean;
}
