import type { ResultDocumentSpec } from "./result-document.js";
import type { LooseRecord, StateValue, StringMap, ValueMap } from "./value-types.js";

export interface ControlOption {
    id: string;
    title?: string;
    label?: string;
    tooltip?: string;
    description?: string;
    iconName?: string;
    textIcon?: string;
    selected?: boolean;
    visibleWhen?: ConditionSpec[];
    /** A checkbox option can't be chosen while any of these match, and commands see it unchecked. */
    disabledWhen?: ConditionSpec[];
    disabledTooltip?: string;
    [key: string]: unknown;
}

export interface ConfigSetting {
    id: string;
    key?: string;
    label?: string;
    value?: StateValue;
    defaultValue?: string;
    options?: ControlOption[];
    dataSource?: LooseRecord;
    kind?: string;
    placeholder?: string;
    tooltip?: string;
    /** A path setting whose folder's contents move with it when the user picks another folder. */
    moveContents?: boolean;
    [key: string]: unknown;
}

export interface ConfigBootstrapScriptSpec {
    path: string;
    arguments?: string[];
    environment?: StringMap;
    workingDirectory?: string;
}

export interface ConfigFileSpec {
    path: string;
    /** Where earlier versions kept the file; the app moves it to path and drops these from saved state. */
    previousPaths?: string[];
    bootstrap?: { mode?: string; script?: ConfigBootstrapScriptSpec };
    [key: string]: unknown;
}

export interface RowColumnSpec {
    id: string;
    /** A row value shown in small text below the cell's own value (the file types under a sample ID, say). */
    detail?: string;
    /** A row value shown when the pointer rests on the cell's value (a build's full name over its short label). */
    valueTooltip?: string;
    /** When true, the column is hidden by default and can be toggled on via the table toolbar. */
    optional?: boolean;
    [key: string]: unknown;
}

export interface RowTagSpec {
    id?: string;
    title?: string;
    [key: string]: unknown;
}

export interface RowSpec {
    id: string;
    title?: string | undefined;
    values?: ValueMap;
    status?: string | undefined;
    tags?: RowTagSpec[];
    tooltip?: string | undefined;
    [key: string]: unknown;
}

export interface RowTemplateSpec {
    id?: string;
    title?: string;
    values?: Record<string, string>;
    status?: string;
    tags?: RowTagSpec[];
    tooltip?: string;
    [key: string]: unknown;
}

export interface LibraryTabSpec {
    id: string;
    label: string;
    /** Show only rows carrying this tag id; omit for an "All" tab. */
    tag?: string;
    /** Show only rows whose status is in this list (e.g. ["installed", "unindexed"]). */
    statuses?: string[];
}

export interface LibraryGroupBySpec {
    /** Row value key to group by (e.g. "role"). */
    value: string;
    /** Minimum rows in a group before collapsing into a summary row (default 3). */
    minCount?: number;
    /** Display labels for group values (localized via the string table). */
    labels?: Record<string, string>;
    /** Optional numeric row value key (bytes) summed for the group summary size. */
    sizeValue?: string;
    /** Always show group members expanded under the group header instead of collapsing. */
    alwaysExpanded?: boolean;
    /** Group values that are never grouped (e.g. ["", "default", "jartools"]). */
    exclude?: string[];
    /** Hoist a single shared action button and shared size onto the group header row. */
    sharedAction?: boolean;
    /** Optional label format for group headers, e.g. "%{group} environment". */
    labelFormat?: string;
}

export interface SectionDialogSpec {
    /** Field values applied when the dialog is closed via Close, Esc, or backdrop click. */
    closeFields?: Record<string, string>;
    /** Dialog width preset. */
    width?: "narrow" | "wide";
}

export interface ControlSpec {
    id: string;
    kind: string;
    label?: string;
    value?: StateValue;
    /** When false, the control keeps its value during the session without saving it to or restoring it from state.json. */
    persist?: boolean;
    multiple?: boolean;
    visibleWhen?: ConditionSpec[];
    pathDisplay?: "absolute";
    pathDisplaySource?: string;
    options?: ControlOption[];
    settings?: ConfigSetting[];
    configFile?: ConfigFileSpec;
    items?: Array<LooseRecord>;
    rows?: RowSpec[];
    rowTemplate?: RowTemplateSpec;
    columns?: RowColumnSpec[];
    rowActions?: ActionSpec[];
    actions?: ActionSpec[];
    dataSource?: LooseRecord;
    /** libraryList: a checkbox on each row; the checked rows' `value` values, one per line, fill the hidden `field`. */
    selectable?: LibrarySelectionSpec;
    /** libraryList: filter tabs shown above the table (e.g. Lab Originals / Generated / All). */
    tabs?: LibraryTabSpec[];
    /** libraryList: show `tabs` only when all conditions match. */
    tabsVisibleWhen?: ConditionSpec[];
    /** libraryList: auto-collapse groups of rows sharing a value when count >= minCount. */
    groupBy?: LibraryGroupBySpec;
    /** libraryList: field ID holding the currently selected row's ID, highlighted in the table. */
    selectedField?: string;
    [key: string]: unknown;
}

/**
 * A list whose rows are checked to act on together: the section's actions read the checked rows as
 * `{{field.all}}` (an argument per row). Rows that leave the list leave the selection.
 */
export interface LibrarySelectionSpec {
    field: string;
    value: string;
    /** A hidden control listing rows (by value) taken out of the list, such as proposals the user removed. */
    removedField?: string;
}

export interface CommandSpec {
    executable: string;
    arguments?: string[];
    optionalArguments?: string[][];
    [key: string]: unknown;
}

export interface ConditionSpec {
    placeholder: string;
    exists?: boolean;
    equals?: string;
    notEquals?: string;
    in?: string[];
    notIn?: string[];
    lessThan?: string;
    lessThanOrEqual?: string;
    greaterThan?: string;
    greaterThanOrEqual?: string;
    [key: string]: unknown;
}

export interface ConfirmationSpec {
    requiredText?: string;
    title?: string;
    message?: string;
    prompt?: string;
    cancelButtonTitle?: string;
    confirmButtonTitle?: string;
    [key: string]: unknown;
}

export interface ActionSpec {
    id?: string;
    title?: string;
    /** The title Advanced mode shows instead of `title`. */
    advancedTitle?: string;
    command?: CommandSpec;
    /** Control id whose selected alignment or variant file opens in the built-in genome viewer instead of running a command. */
    viewerInput?: string;
    /** Sets these fields (field id to a value that may use placeholders such as `{{row.path}}`) instead of running a command. */
    setFields?: Record<string, string>;
    /** Sets these fields after the action's command succeeds with exit code 0 (e.g. to close a dialog). */
    afterSuccessSetFields?: Record<string, string>;
    /** With `setFields`: the page to show afterwards. */
    openPage?: string;
    /** Optional 1-based button row inside the section's actions area. */
    row?: number;
    /** When true, clicking Continue in the missing-prerequisites dialog runs the action without downloading missing reference data. */
    allowContinueWithoutPrerequisites?: boolean;
    /** Optional per-row inline selector rendered beside this row action or below a named column cell (injects `row.<key>`). */
    rowOption?: {
        key: string;
        column?: string;
        default?: string;
        options: Array<{ id: string; title: string }>;
    };
    precheck?: LooseRecord;
    confirm?: ConfirmationSpec;
    /** A section's main action is `primary`; actions otherwise default to secondary styling. */
    role?: string;
    iconName?: string;
    textIcon?: string;
    visibleWhen?: ConditionSpec[];
    disabledWhen?: ConditionSpec[];
    disabledTooltip?: string;
    /** Runs the action as a job on the bundle's job server when it is available; `command` is the fallback. */
    serverOperation?: ServerOperationSpec;
    /** The command line the bundle's prerequisite check is given for this action, when its executable is a wrapper the check can't read. */
    prerequisiteArguments?: string[];
    /** The placeholder naming the job's main input, shown in the Jobs list; else the first file path control the command uses. */
    primaryInput?: string;
    /** Ask for the run's result card (the manifest's `resultDocument.cardArguments`, or a job's `card`) and show it when the run ends. */
    resultCard?: boolean;
    /** Output roles in order of preference: when the run ends, the first output it wrote with one of them opens in the system's default app. */
    openOutput?: string[];
    /** A small edit (such as removing a file from a list) that runs without a Jobs entry or Run history; a failure still shows an error. */
    quiet?: boolean;
    /** A list's row action: `leading` shows it before the row's first column instead of in the actions column. */
    placement?: "leading" | "trailing";
    /** A section action: shown right after this control (the field it acts on) instead of below all the controls. */
    afterControl?: string;
    inControlHeader?: string;
    /** A section action: shown in the section's header bar instead of below its controls. */
    inSectionHeader?: boolean;
    [key: string]: unknown;
}

/**
 * Checks, before an action runs, for data it needs that isn't installed yet (devdocs/prerequisites.md). `command`
 * gets the action's command line appended and prints `{"missing": [MissingPrerequisite...]}`; each item's
 * `installArguments` are run with `command.executable` to install it.
 */
export interface PrerequisitesSpec {
    command: CommandSpec;
    /** The executables whose actions are checked, each with the arguments put before the action's own. */
    executables: Record<string, string[]>;
    /** A string-table key per item kind, formatting `%{name}` into what the dialog lists, e.g. "%{name} reference genome". */
    kindLabels?: StringMap;
}

/** One thing an action needs that isn't installed, as the bundle's prerequisite check reports it. */
export interface MissingPrerequisite {
    id: string;
    kind: string;
    name: string;
    /** Arguments for the check's executable that install it, or null when the user has to provide it. */
    installArguments: string[] | null;
}

/** An operation on the bundle's job server: `POST {url}/ops/{operation}` with `parameters` as the JSON body. */
export interface ServerOperationSpec {
    operation: string;
    /** String values are interpolated; those that end up empty are left out. Other JSON values are sent as written. */
    parameters?: LooseRecord;
}

/** A long-running local server, started on first use, that runs actions as cancellable jobs (devdocs/job-server.md). */
export interface JobServerSpec {
    /** Prints `{"url": ..., "token": ...}` as a line of JSON on stdout once it is listening. */
    command: CommandSpec;
    startupTimeoutSeconds?: number;
}

export interface PageSection {
    id?: string;
    title?: string;
    /** A one-line navigation section. Its title is the button label. */
    pageLink?: string;
    controls?: ControlSpec[];
    actions?: ActionSpec[];
    dataSource?: LooseRecord;
    visibleWhen?: ConditionSpec[];
    /** Starts closed, showing only its title, until the user opens it. */
    collapsed?: boolean;
    /** Renders this section (and its continuing subsections) inside a modal dialog when visible. */
    dialog?: SectionDialogSpec;
    [key: string]: unknown;
}

export interface BundlePage {
    id: string;
    title: string;
    sections?: PageSection[];
    [key: string]: unknown;
}

export interface SetupStep {
    id: string;
    kind: string;
    label?: string;
    value?: string;
    arguments?: string[];
    workingDirectory?: string;
    environment?: StringMap;
    optional?: boolean;
    requiresAdmin?: boolean;
    platforms?: string[];
    toolVersion?: string;
    toolVersionFile?: string;
    installedVersionFile?: string;
    legacyPixiVersionFile?: string;
    [key: string]: unknown;
}

export interface SetupSpec {
    steps?: SetupStep[];
    /** Where to report a setup that failed or never ran; the app offers it before setup has installed anything. */
    problemReport?: ProblemReportSpec;
    [key: string]: unknown;
}

/** A GitHub new-issue link the app fills in: `title`, and the report in `field` (an issue form's field id, or `body`). */
export interface ProblemReportSpec {
    url: string;
    field?: string;
}

export interface BundleManifest {
    /**
     * A visible folder directly in the user's home for {{usersWorkspace}}, like ~/my-app: the settings file and the
     * folders the user manages, which they may move. Without it, {{usersWorkspace}} is the hidden {{bundleWorkspace}}.
     */
    defaultUsersWorkspace?: string;
    id?: string;
    displayName?: string;
    /** Hides bundle switching in the regular UI; native debug builds still expose it. */
    hideBundleLoader?: boolean;
    iconPath?: string;
    pages: BundlePage[];
    setup?: SetupSpec;
    uninstall?: SetupSpec;
    defaultLocalizationCode?: string;
    exitCodeReference?: ExitCodeReference[];
    jobServer?: JobServerSpec;
    resultDocument?: ResultDocumentSpec;
    prerequisites?: PrerequisitesSpec;
    selection?: SelectionSpec;
    [key: string]: unknown;
}

/**
 * What the user has chosen to work on (WGS Extract: a My Genomes entry), shown above the Basic / Advanced switch while
 * `field` has a value. Clicking it opens `page`; its clear button empties `field` and `clearFields`.
 */
export interface SelectionSpec {
    field: string;
    page?: string;
    clearFields?: string[];
    /** The badge's tooltip; `{{value}}` is the selection. */
    tooltip?: string;
    clearTitle?: string;
}

export interface ExitCodeReference {
    code: string | number;
    severity?: string;
    symbol?: string;
    title?: string;
    summary?: string;
    [key: string]: unknown;
}
