import { access, readFile, rename } from "node:fs/promises";
import path from "node:path";
import { maxClassicRecentActions, type JobSummary } from "../../../shared/job-history.js";
import {
    healthGateConsentVersion,
    isHealthGateAcknowledged,
    normalizeHealthGateConsentVersion,
} from "../../../shared/policy.js";
import type { LooseRecord, SetupRun, StringMap, ValueMap } from "../../../shared/types.js";
import { normalizeUIMode, type UIMode } from "../../../shared/ui-mode.js";
import { writeFileAtomically } from "./atomic-file.js";
import { errnoCode, errorMessage } from "./errors.js";
import { normalizeJobHistory } from "./job-history-records.js";
import { withSettingsFileLock } from "./settings-lock.js";

/** The per-bundle UI state persisted in the workspace's state.json. */
export type BundleState = {
    localizationCode: string | null;
    configFilePaths: StringMap;
    fieldValues: ValueMap;
    autoFilledFieldIDs: string[];
    checkedOptions: Record<string, string[]>;
    selectedPageID: string | null;
    sectionExpansion: Record<string, boolean>;
    setupRun: SetupRun | null;
    jobHistory: JobSummary[];
    dismissedJobIDs: string[];
    iconSet: "emoji" | "platform";
    colorTheme: "light" | "dark" | "system";
    useNamesInLinks: boolean;
    /** The New UI shows health and medicine tasks once this is acknowledged. */
    healthTasksAcknowledged: boolean;
    /** Policy consent_version acknowledged for HealthGate (0 = not acknowledged). */
    healthTasksConsentVersion: number;
    webUIFont: "sfPro" | "system";
    uiMode: UIMode;
};

/** A partial state update; appearance values are normalized and setup runs are stored as given. */
export type BundleStateUpdate = {
    [Key in Exclude<keyof BundleState, "iconSet" | "colorTheme" | "useNamesInLinks" | "healthTasksAcknowledged" | "healthTasksConsentVersion" | "webUIFont" | "uiMode" | "setupRun" | "jobHistory" | "dismissedJobIDs">]?: BundleState[Key];
} & {
    finishedJob?: JobSummary;
    /** Saved Run history entries to remove (the Jobs list's Delete). */
    removedJobIDs?: string[];
    dismissJobID?: string;
    setupRun?: SetupRun | LooseRecord | null;
    iconSet?: unknown;
    colorTheme?: unknown;
    useNamesInLinks?: unknown;
    healthTasksAcknowledged?: unknown;
    healthTasksConsentVersion?: unknown;
    webUIFont?: unknown;
    uiMode?: unknown;
};

export function normalizeIconSet(value: unknown): BundleState["iconSet"] {
    return value === "emoji" ? "emoji" : "platform";
}
export function normalizeColorTheme(value: unknown): BundleState["colorTheme"] {
    return value === "light" || value === "dark" ? value : "system";
}
export function normalizeUseNamesInLinks(value: unknown): boolean {
    return value !== false;
}
export function normalizeWebUIFont(value: unknown): BundleState["webUIFont"] {
    return value === "sfPro" ? "sfPro" : "system";
}
export const bundleStateFileName = "state.json";

export function bundleStatePath(bundleRoot: string) {
    return path.join(bundleRoot, bundleStateFileName);
}
export function emptyBundleState(): BundleState {
    return {
        localizationCode: null,
        configFilePaths: {},
        fieldValues: {},
        autoFilledFieldIDs: [],
        checkedOptions: {},
        selectedPageID: null,
        sectionExpansion: {},
        setupRun: null,
        jobHistory: [],
        dismissedJobIDs: [],
        iconSet: "platform",
        colorTheme: "system",
        useNamesInLinks: true,
        healthTasksAcknowledged: false,
        healthTasksConsentVersion: 0,
        webUIFont: "system",
        uiMode: "basic",
    };
}
let saveBundleStateQueue: Promise<unknown> = Promise.resolve();
const bundleStateWarnings = new Map<string, string>();
const admittedStateWritesByRoot = new Map<string, Set<Promise<void>>>();
const maxDismissedJobs = 512;

export const bundleStateIO = {
    readFile,
    writeFileAtomically,
};

export type BundleReplacementContext = {
    setupContextChanging?: boolean;
    setupRevision?: number;
    bundleGeneration?: number;
};

function trackAdmittedStateWrite(bundleRoot: string): () => void {
    const key = path.resolve(bundleRoot);
    let resolve!: () => void;
    const pending = new Promise<void>((res) => {
        resolve = res;
    });
    let entries = admittedStateWritesByRoot.get(key);
    if (!entries) {
        entries = new Set();
        admittedStateWritesByRoot.set(key, entries);
    }
    entries.add(pending);
    let released = false;
    return () => {
        if (released) {
            return;
        }
        released = true;
        entries.delete(pending);
        if (entries.size === 0) {
            admittedStateWritesByRoot.delete(key);
        }
        resolve();
    };
}

/** Waits for already-admitted state-file writes (never unfinished HTTP request bodies) to finish committing. */
export async function waitForAdmittedBundleStateWrites(bundleRoot?: string): Promise<void> {
    const key = bundleRoot ? path.resolve(bundleRoot) : undefined;
    for (;;) {
        const pending = key
            ? [...(admittedStateWritesByRoot.get(key) ?? [])]
            : [...admittedStateWritesByRoot.values()].flatMap((entries) => [...entries]);
        if (pending.length === 0) {
            return;
        }
        await Promise.allSettled(pending);
    }
}

/**
 * Replaces the active bundle after stopping new generation-gated saves and draining already-admitted
 * state-file writes so a switch cannot overtake an in-flight write on disk.
 */
export async function replaceBundleContext<Prepared>(
    context: BundleReplacementContext,
    prepare: () => Promise<Prepared>,
    commit: (prepared: Prepared) => void,
    beforeCommit?: () => Promise<void>,
): Promise<Prepared> {
    const prepared = await prepare();
    context.setupContextChanging = true;
    try {
        await beforeCommit?.();
        await waitForAdmittedBundleStateWrites();
        commit(prepared);
        context.setupRevision = (context.setupRevision ?? 0) + 1;
        context.bundleGeneration = (context.bundleGeneration ?? 0) + 1;
    }
    finally {
        context.setupContextChanging = false;
    }
    return prepared;
}

export function isJobID(value: unknown): value is string {
    return typeof value === "string" && /^[A-Za-z0-9-]{1,128}$/.test(value);
}

function normalizeDismissedJobs(value: unknown): string[] {
    return Array.isArray(value) ? [...new Set(value.filter(isJobID))].slice(-maxDismissedJobs) : [];
}

/**
 * Reads state.json. A file that does not parse is moved aside (never silently overwritten) and a warning
 * is queued for `takeBundleStateWarning`, so the UI can tell the user their saved state was reset.
 */
export async function loadBundleState(bundleRoot: string): Promise<BundleState> {
    await waitForAdmittedBundleStateWrites(bundleRoot);
    return loadBundleStateFile(bundleStatePath(bundleRoot), bundleRoot);
}

async function loadBundleStateFile(statePath: string, bundleRoot: string): Promise<BundleState> {
    let text: string;
    try {
        text = await bundleStateIO.readFile(statePath, "utf8");
    }
    catch (error) {
        if (errnoCode(error) === "ENOENT") {
            return emptyBundleState();
        }
        throw error;
    }
    let state: Partial<BundleState>;
    try {
        const parsed: unknown = JSON.parse(text);
        if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed)) {
            throw new Error("expected a JSON object");
        }
        state = parsed;
    }
    catch (error) {
        const backupPath = `${statePath}.corrupt-${new Date().toISOString().replaceAll(":", "-")}`;
        await rename(statePath, backupPath);
        const warning = `Saved app state could not be read (${errorMessage(error)}); it was reset and the old file was kept at ${backupPath}.`;
        console.warn(warning);
        bundleStateWarnings.set(bundleRoot, warning);
        return emptyBundleState();
    }
    return {
        localizationCode: state.localizationCode ?? null,
        configFilePaths: state.configFilePaths ?? {},
        fieldValues: state.fieldValues ?? {},
        autoFilledFieldIDs: Array.isArray(state.autoFilledFieldIDs) ? state.autoFilledFieldIDs.filter((id) => typeof id === "string") : [],
        checkedOptions: state.checkedOptions ?? {},
        selectedPageID: state.selectedPageID ?? null,
        sectionExpansion: Object.fromEntries(Object.entries(state.sectionExpansion ?? {}).filter(([, value]) => typeof value === "boolean")),
        setupRun: state.setupRun ?? null,
        jobHistory: normalizeJobHistory(state.jobHistory),
        dismissedJobIDs: normalizeDismissedJobs(state.dismissedJobIDs),
        iconSet: normalizeIconSet(state.iconSet),
        colorTheme: normalizeColorTheme(state.colorTheme),
        useNamesInLinks: normalizeUseNamesInLinks(state.useNamesInLinks),
        ...(() => {
            const consentVersion = normalizeHealthGateConsentVersion(
                state.healthTasksConsentVersion,
                state.healthTasksAcknowledged,
            );
            return {
                healthTasksAcknowledged: isHealthGateAcknowledged(consentVersion),
                healthTasksConsentVersion: consentVersion,
            };
        })(),
        webUIFont: normalizeWebUIFont(state.webUIFont),
        uiMode: normalizeUIMode(state.uiMode),
    };
}
export function takeBundleStateWarning(bundleRoot: string): string | undefined {
    const warning = bundleStateWarnings.get(bundleRoot);
    bundleStateWarnings.delete(bundleRoot);
    return warning;
}
/** A bundle may seed user settings, but only runs in the workspace can authorize history cards. */
export async function seedBundleState(source: string, bundleRoot: string): Promise<void> {
    let releaseAdmittedWrite: (() => void) | undefined;
    try {
        await withSettingsFileLock(bundleStatePath(bundleRoot), async (target) => {
            try {
                await access(target);
                return;
            }
            catch (error) {
                if (errnoCode(error) !== "ENOENT") throw error;
            }
            releaseAdmittedWrite = trackAdmittedStateWrite(bundleRoot);
            const text = await readFile(source, "utf8");
            let defaults: unknown;
            try {
                defaults = JSON.parse(text);
            }
            catch {
                // Keep the original text so first load can report and back up malformed defaults.
            }
            if (defaults && typeof defaults === "object" && "jobHistory" in defaults) {
                delete defaults.jobHistory;
                await bundleStateIO.writeFileAtomically(target, `${JSON.stringify(defaults, null, 2)}\n`);
            } else {
                await bundleStateIO.writeFileAtomically(target, text);
            }
        });
    }
    finally {
        releaseAdmittedWrite?.();
    }
}

export type BundleStateWriteStage = "admit" | "commit";

export async function saveBundleState(
    partialState: BundleStateUpdate,
    bundleRoot: string,
    beforeWrite?: (stage: BundleStateWriteStage) => void,
): Promise<BundleState> {
    const saveOperation = saveBundleStateQueue.then(async () => {
        beforeWrite?.("admit");
        let releaseAdmittedWrite: (() => void) | undefined;
        try {
            return await withSettingsFileLock(bundleStatePath(bundleRoot), async (target) => {
                beforeWrite?.("admit");
                // Register synchronously after validation so any bundle replacement started after this point drains us.
                releaseAdmittedWrite = trackAdmittedStateWrite(bundleRoot);
                const current = await loadBundleStateFile(target, bundleRoot);
                const next: BundleState = {
                    localizationCode: Object.hasOwn(partialState, "localizationCode") ? partialState.localizationCode ?? null : current.localizationCode,
                    configFilePaths: partialState.configFilePaths ?? current.configFilePaths,
                    fieldValues: partialState.fieldValues ?? current.fieldValues,
                    autoFilledFieldIDs: partialState.autoFilledFieldIDs ?? current.autoFilledFieldIDs,
                    checkedOptions: partialState.checkedOptions ?? current.checkedOptions,
                    selectedPageID: Object.hasOwn(partialState, "selectedPageID") ? partialState.selectedPageID ?? null : current.selectedPageID,
                    sectionExpansion: { ...current.sectionExpansion, ...partialState.sectionExpansion },
                    // Setup runs are validated as objects at the request boundary and stored as reported.
                    setupRun: Object.hasOwn(partialState, "setupRun") ? (partialState.setupRun ?? null) as SetupRun | null : current.setupRun,
                    jobHistory: (partialState.finishedJob ? [...current.jobHistory, partialState.finishedJob].slice(-maxClassicRecentActions) : current.jobHistory)
                        .filter((job) => !partialState.removedJobIDs?.includes(job.id)),
                    dismissedJobIDs: partialState.dismissJobID
                        ? normalizeDismissedJobs([...current.dismissedJobIDs.filter((id) => id !== partialState.dismissJobID), partialState.dismissJobID])
                        : current.dismissedJobIDs,
                    iconSet: Object.hasOwn(partialState, "iconSet") ? normalizeIconSet(partialState.iconSet) : current.iconSet,
                    colorTheme: Object.hasOwn(partialState, "colorTheme")
                        ? normalizeColorTheme(partialState.colorTheme)
                        : current.colorTheme,
                    useNamesInLinks: Object.hasOwn(partialState, "useNamesInLinks")
                        ? normalizeUseNamesInLinks(partialState.useNamesInLinks)
                        : current.useNamesInLinks,
                    ...(() => {
                        const explicitVersion = normalizeHealthGateConsentVersion(
                            partialState.healthTasksConsentVersion,
                        );
                        const legacyVersion = partialState.healthTasksAcknowledged === true
                            ? healthGateConsentVersion()
                            : 0;
                        const nextConsentVersion = Math.max(
                            current.healthTasksConsentVersion,
                            explicitVersion,
                            legacyVersion,
                        );
                        return {
                            healthTasksAcknowledged: isHealthGateAcknowledged(nextConsentVersion),
                            healthTasksConsentVersion: nextConsentVersion,
                        };
                    })(),
                    webUIFont: Object.hasOwn(partialState, "webUIFont") ? normalizeWebUIFont(partialState.webUIFont) : current.webUIFont,
                    uiMode: Object.hasOwn(partialState, "uiMode") ? normalizeUIMode(partialState.uiMode) : current.uiMode,
                };
                beforeWrite?.("commit");
                await bundleStateIO.writeFileAtomically(target, `${JSON.stringify(next, null, 2)}\n`);
                return next;
            });
        }
        finally {
            releaseAdmittedWrite?.();
        }
    });
    saveBundleStateQueue = saveOperation.then(() => undefined, () => undefined);
    return saveOperation;
}
