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

export type BundleToken = {
    readonly saveContext: SaveContext;
    readonly bundleGeneration: number;
    readonly bundleRootPath: string;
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

/** Captures the active bundle instance before async work so stale continuations can be discarded after a switch. */
export function captureBundleToken(): BundleToken {
    return {
        saveContext: activeSaveContext,
        bundleGeneration: state.bundleGeneration,
        bundleRootPath: state.bundleRootPath,
    };
}

export function isBundleTokenCurrent(token: BundleToken): boolean {
    return (
        !token.saveContext.invalidated &&
        token.saveContext === activeSaveContext &&
        state.bundleGeneration === token.bundleGeneration &&
        state.bundleRootPath === token.bundleRootPath
    );
}

/** Per-bundle FIFO task queue that drops stale work after a bundle switch without blocking the replacement bundle. */
export function createBundleQueue() {
    const queues = new WeakMap<SaveContext, Promise<void>>();
    return (bundleToken: BundleToken, task: () => Promise<void>): Promise<void> => {
        if (!isBundleTokenCurrent(bundleToken)) {
            return Promise.resolve();
        }
        const previous = queues.get(bundleToken.saveContext) ?? Promise.resolve();
        const run = previous.then(async () => {
            if (!isBundleTokenCurrent(bundleToken)) {
                return;
            }
            await task();
        });
        queues.set(bundleToken.saveContext, run.catch(() => undefined));
        return run;
    };
}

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

async function sendStatePatch(bundleToken: BundleToken, patch: Record<string, unknown>) {
    const { saveContext, bundleGeneration } = bundleToken;
    for (;;) {
        await waitForSwitchGate();
        if (!isBundleTokenCurrent(bundleToken)) {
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
                if (!isBundleTokenCurrent(bundleToken)) {
                    return;
                }
                continue;
            }
            if (!saveContext.invalidated && saveContext.failedSwitches > failedSwitchesBefore && isBundleTokenCurrent(bundleToken)) {
                continue;
            }
            return;
        }
    }
}

export async function saveStatePatch(patch: Record<string, unknown>, bundleToken: BundleToken = captureBundleToken()) {
    if (suppressSaves || !isBundleTokenCurrent(bundleToken)) {
        return;
    }
    await sendStatePatch(bundleToken, patch);
}

function enqueueSave(
    bundleToken: BundleToken,
    queueKey: "stateQueue" | "sectionQueue",
    patch: Record<string, unknown>,
) {
    const { saveContext } = bundleToken;
    const save = saveContext[queueKey].then(() => sendStatePatch(bundleToken, patch));
    saveContext[queueKey] = save.catch(() => undefined);
    return save;
}

export async function persistBundleState(
    options: PersistBundleStateOptions = {},
    bundleToken: BundleToken = captureBundleToken(),
) {
    if (suppressSaves || !isBundleTokenCurrent(bundleToken)) {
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
    await enqueueSave(bundleToken, "stateQueue", patch);
}

/** Keep overlapping section clicks in order without blocking field saves. */
export async function persistSectionExpansion(
    sectionExpansion: Record<string, boolean>,
    bundleToken: BundleToken = captureBundleToken(),
) {
    if (suppressSaves || !isBundleTokenCurrent(bundleToken)) {
        return;
    }
    Object.assign(state.sectionExpansion, sectionExpansion);
    await enqueueSave(
        bundleToken,
        "sectionQueue",
        { sectionExpansion: { ...sectionExpansion } },
    );
}

export function waitForSectionSaves() {
    return activeSaveContext.sectionQueue;
}
