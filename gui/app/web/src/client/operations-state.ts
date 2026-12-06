import { api, ApiResponseError } from "./api.js";
import { state } from "./state.js";

export const STALE_BUNDLE_GENERATION_STATUS = 412;
export const STALE_BUNDLE_GENERATION_CODE = "stale_bundle_generation";

export type PersistBundleStateOptions = {
    removeFieldIDs?: string[];
    removeCheckedIDs?: string[];
};

type SaveContext = {
    stateQueue: Promise<void>;
    sectionQueue: Promise<void>;
    invalidated: boolean;
    failedSwitches: number;
};

function createSaveContext(): SaveContext {
    return {
        stateQueue: Promise.resolve(),
        sectionQueue: Promise.resolve(),
        invalidated: false,
        failedSwitches: 0,
    };
}

let activeSaveContext = createSaveContext();
let activeSwitchGate: Promise<void> | null = null;
let suppressSaves = false;

export type BundleSwitchGuard = {
    /** Called once `/api/bundle/load` succeeds, before resetting client state and bootstrapping the replacement bundle. */
    commit: () => void;
    /** Called in `finally`; rolls back a failed switch if `commit()` was not called, and re-enables saves. */
    finish: () => void;
};

/**
 * Coordinates state and section saves across a bundle switch:
 * - While `/api/bundle/load` is in flight, queued saves pause instead of dropping so a failed load keeps pending edits.
 * - On `commit()`, the old bundle's save context is invalidated and replaced with fresh queues so queued old-bundle
 *   saves drop silently and new-bundle saves never deadlock behind a held old request.
 * - Between `commit()` and `finish()` (while bootstrapping the replacement bundle), stray saves are suppressed.
 */
export function beginBundleSwitch(): BundleSwitchGuard {
    let resolveGate!: () => void;
    const gate = new Promise<void>((resolve) => {
        resolveGate = resolve;
    });
    activeSwitchGate = gate;
    let committed = false;
    let finished = false;
    const releaseGate = () => {
        if (activeSwitchGate === gate) {
            activeSwitchGate = null;
        }
        resolveGate();
    };
    return {
        commit() {
            if (committed || finished) {
                return;
            }
            committed = true;
            activeSaveContext.invalidated = true;
            activeSaveContext = createSaveContext();
            suppressSaves = true;
            releaseGate();
        },
        finish() {
            if (finished) {
                return;
            }
            finished = true;
            if (committed) {
                suppressSaves = false;
            } else {
                activeSaveContext.failedSwitches += 1;
                releaseGate();
            }
        },
    };
}

function isStaleBundleSaveError(error: unknown): boolean {
    if (!(error instanceof ApiResponseError)) {
        return false;
    }
    if (error.status === STALE_BUNDLE_GENERATION_STATUS) {
        return true;
    }
    return Boolean(
        error.body &&
        typeof error.body === "object" &&
        "code" in error.body &&
        error.body.code === STALE_BUNDLE_GENERATION_CODE,
    );
}

async function waitForSwitchGate() {
    while (activeSwitchGate) {
        await activeSwitchGate;
    }
}

async function sendStatePatch(
    saveContext: SaveContext,
    bundleGeneration: number,
    bundleRoot: string,
    patch: Record<string, unknown>,
) {
    for (;;) {
        await waitForSwitchGate();
        if (saveContext.invalidated || state.bundleGeneration !== bundleGeneration || state.bundleRootPath !== bundleRoot) {
            return;
        }
        const failedSwitchesBefore = saveContext.failedSwitches;
        try {
            await api<void>("/api/state/save", {
                method: "POST",
                body: {
                    bundleGeneration,
                    state: patch,
                },
            });
            return;
        }
        catch (error) {
            if (!isStaleBundleSaveError(error)) {
                throw error;
            }
            // A 412 can happen while a bundle switch is in flight (`setupContextChanging`). Wait for the
            // switch outcome and replay in queue order if the switch fails, or discard once it commits.
            if (activeSwitchGate !== null) {
                await waitForSwitchGate();
                if (saveContext.invalidated || state.bundleGeneration !== bundleGeneration || state.bundleRootPath !== bundleRoot) {
                    return;
                }
                continue;
            }
            if (!saveContext.invalidated && saveContext.failedSwitches > failedSwitchesBefore) {
                continue;
            }
            return;
        }
    }
}

export async function saveStatePatch(patch: Record<string, unknown>, bundleGeneration = state.bundleGeneration) {
    if (suppressSaves) {
        return;
    }
    await sendStatePatch(activeSaveContext, bundleGeneration, state.bundleRootPath, patch);
}

function enqueueSave(
    saveContext: SaveContext,
    queueKey: "stateQueue" | "sectionQueue",
    bundleGeneration: number,
    bundleRoot: string,
    patch: Record<string, unknown>,
) {
    const save = saveContext[queueKey].then(() => sendStatePatch(saveContext, bundleGeneration, bundleRoot, patch));
    saveContext[queueKey] = save.catch(() => undefined);
    return save;
}

export async function persistBundleState(options: PersistBundleStateOptions = {}) {
    if (suppressSaves) {
        return;
    }
    const fieldValues = { ...state.fieldValues };
    for (const id of options.removeFieldIDs ?? []) {
        delete fieldValues[id];
    }
    const checkedOptions = Object.fromEntries(Object.entries(state.checkedOptions).map(([key, selected]) => [
        key,
        [...(selected instanceof Set ? selected : new Set(Array.isArray(selected) ? selected : []))].sort(),
    ]));
    for (const id of options.removeCheckedIDs ?? []) {
        delete checkedOptions[id];
    }
    const patch = {
        localizationCode: state.usingSystemDefaultLocale ? null : state.localizationCode,
        configFilePaths: { ...state.configFilePaths },
        fieldValues,
        autoFilledFieldIDs: [...state.autoFilledFieldIDs].filter((id) => Object.hasOwn(fieldValues, id)),
        checkedOptions,
        selectedPageID: state.activePageID,
        iconSet: state.iconSet,
        colorTheme: state.colorTheme,
        webUIFont: state.webUIFont,
        uiMode: state.uiMode,
    };
    await enqueueSave(activeSaveContext, "stateQueue", state.bundleGeneration, state.bundleRootPath, patch);
}

/** Keep overlapping section clicks in order without blocking field saves. */
export async function persistSectionExpansion(sectionExpansion: Record<string, boolean>) {
    if (suppressSaves) {
        return;
    }
    Object.assign(state.sectionExpansion, sectionExpansion);
    await enqueueSave(
        activeSaveContext,
        "sectionQueue",
        state.bundleGeneration,
        state.bundleRootPath,
        { sectionExpansion: { ...sectionExpansion } },
    );
}

export function waitForSectionSaves() {
    return activeSaveContext.sectionQueue;
}
