import { allControls } from "../../../shared/rendering.js";
import {
    api,
    ApiResponseError,
    isStaleBundleGenerationError,
    registerBundleRequestTracker,
    STALE_BUNDLE_GENERATION_CODE,
    STALE_BUNDLE_GENERATION_STATUS,
} from "./api.js";
import { desktopText } from "./desktop-text.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

export { STALE_BUNDLE_GENERATION_CODE, STALE_BUNDLE_GENERATION_STATUS };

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
let bundleSwitching = false;
let previousAppInert: boolean | null = null;

/** True from bundle switch commit until the replacement manifest is installed and rendered. */
export function isBundleSwitching(): boolean {
    return bundleSwitching;
}

function setBundleSwitchingUI(busy: boolean) {
    if (typeof document === "undefined") {
        return;
    }
    const status = document.querySelector<HTMLElement>("#bundle-switch-status");
    if (status) {
        status.textContent = busy ? desktopText("desktop.loadingBundle") : "";
    }
    const app = document.querySelector<HTMLElement>("#app");
    if (!app) {
        return;
    }
    if (busy) {
        if (app.dataset.bundleSwitching !== "true") {
            previousAppInert = app.inert;
        }
        app.inert = true;
        app.setAttribute("aria-busy", "true");
        app.dataset.bundleSwitching = "true";
        app.dataset.state = "switching";
        return;
    }
    if (app.dataset.bundleSwitching === "true") {
        app.inert = previousAppInert ?? false;
        previousAppInert = null;
        app.removeAttribute("aria-busy");
        delete app.dataset.bundleSwitching;
        if (app.dataset.state === "switching") {
            app.dataset.state = "ready";
        }
    }
}

/** Updates `#app`'s overlay inert lock without overriding an active bundle-switching inert gate. */
export function setAppOverlayInert(locked: boolean) {
    if (typeof document === "undefined") {
        return;
    }
    const app = document.querySelector<HTMLElement>("#app");
    if (!app) {
        return;
    }
    if (app.dataset?.bundleSwitching === "true") {
        previousAppInert = locked;
        app.inert = true;
        return;
    }
    app.inert = locked;
}

/** Re-applies the switching busy/inert state on `#app` (e.g. after closing old-bundle overlays). */
export function syncBundleSwitchingUI() {
    setBundleSwitchingUI(bundleSwitching || activeSwitchGate !== null);
}

/** Clears the switching busy/inert state on `#app` once the replacement bundle or error view is rendered. */
export function clearBundleSwitchingUI() {
    setBundleSwitchingUI(false);
}

/**
 * Ends the switching phase once `bootstrap()` has installed the replacement manifest, root path, and generation
 * into `state`, right before `render()` kicks off the replacement bundle's own initialization reads.
 */
export function completeBundleInstall() {
    if (bundleSwitching || activeSaveContext.invalidated) {
        activeSaveContext = createSaveContext();
    }
    bundleSwitching = false;
    state.bundleStateStale = false;
}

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
        !bundleSwitching &&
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
    /** Called in `finally`; rolls back a failed switch if `commit()` was not called, and finalizes switching state. */
    finish: (bootstrapSucceeded?: boolean) => void;
};

/**
 * Coordinates state saves and bundle-bound operations across a bundle switch:
 * - While `/api/bundle/load` is in flight, `#app` is marked inert and `aria-busy="true"` (with an outside live
 *   status region) so old controls cannot be interacted with, while pre-switch queued saves continue sending to
 *   bundle A and replay via the 412 wait-and-replay loop if the server is already in `setupContextChanging`.
 * - On `commit()`, the old bundle's save context is invalidated and replaced with an invalidated switching context
 *   (`bundleSwitching = true`) so `waitForSectionSaves()` never deadlocks behind held old saves, queued old-bundle
 *   saves drop silently, and any newly captured token during switching is never current.
 * - `completeBundleInstall()` (or `finish(true)` fallback) exits the switching phase once the replacement manifest is
 *   installed; if `bootstrap()` reports failure (`finish(false)`), the context stays invalidated so stale operations
 *   cannot fire against the replacement server bundle.
 */
export function beginBundleSwitch(): BundleSwitchGuard {
    let resolveGate!: () => void;
    const gate = new Promise<void>((resolve) => {
        resolveGate = resolve;
    });
    activeSwitchGate = gate;
    setBundleSwitchingUI(true);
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
            activeSaveContext.invalidated = true;
            bundleSwitching = true;
            // Old-bundle overlays are closed after commit, so finishing must not restore their inert lock.
            previousAppInert = false;
            setBundleSwitchingUI(true);
            releaseGate();
        },
        finish(bootstrapSucceeded = true) {
            if (finished) {
                return;
            }
            finished = true;
            if (committed) {
                if (bundleSwitching) {
                    bundleSwitching = false;
                    if (bootstrapSucceeded) {
                        activeSaveContext = createSaveContext();
                    }
                    clearBundleSwitchingUI();
                }
            } else {
                activeSaveContext.failedSwitches += 1;
                releaseGate();
                clearBundleSwitchingUI();
            }
        },
    };
}

function markBundleStateStale() {
    if (!state.bundleStateStale) {
        state.bundleStateStale = true;
        scheduleRender();
    }
}

registerBundleRequestTracker(() => {
    const saveContext = activeSaveContext;
    const failedSwitchesBefore = saveContext.failedSwitches;
    return (error, requestedGeneration) => {
        if (!isStaleBundleGenerationError(error)) {
            return;
        }
        if (activeSwitchGate !== null || bundleSwitching || saveContext.invalidated || saveContext !== activeSaveContext) {
            return;
        }
        if (saveContext.failedSwitches > failedSwitchesBefore) {
            return;
        }
        if (typeof requestedGeneration === "number" && requestedGeneration !== state.bundleGeneration) {
            return;
        }
        markBundleStateStale();
    };
});

async function waitForSwitchGate() {
    while (activeSwitchGate) {
        await activeSwitchGate;
    }
}

export type BundleSwitchReplayOutcome<T> =
    | { status: "ok"; value: T }
    | { status: "discarded" }
    | { status: "stale"; error: ApiResponseError };

/**
 * Runs a bundle-bound save and replays it if HTTP 412 arrives because a local bundle switch was in flight
 * and then failed. Discards silently if the switch commits; flags `state.bundleStateStale` on unexpected 412.
 */
export async function withBundleSwitchReplay<T>(
    bundleToken: BundleToken,
    send: () => Promise<T>,
): Promise<BundleSwitchReplayOutcome<T>> {
    const { saveContext } = bundleToken;
    for (;;) {
        if (!isBundleTokenCurrent(bundleToken)) {
            return { status: "discarded" };
        }
        const failedSwitchesBefore = saveContext.failedSwitches;
        try {
            const value = await send();
            if (!isBundleTokenCurrent(bundleToken)) {
                return { status: "discarded" };
            }
            return { status: "ok", value };
        }
        catch (error) {
            if (!isStaleBundleGenerationError(error)) {
                throw error;
            }
            // A 412 can happen while a bundle switch is in flight (`setupContextChanging`). Wait for the
            // switch outcome and replay if the switch fails, or discard once it commits.
            if (activeSwitchGate !== null) {
                await waitForSwitchGate();
                if (!isBundleTokenCurrent(bundleToken)) {
                    return { status: "discarded" };
                }
                continue;
            }
            if (!saveContext.invalidated && saveContext.failedSwitches > failedSwitchesBefore && isBundleTokenCurrent(bundleToken)) {
                continue;
            }
            if (!isBundleTokenCurrent(bundleToken)) {
                return { status: "discarded" };
            }
            markBundleStateStale();
            return { status: "stale", error };
        }
    }
}

async function sendStatePatch(bundleToken: BundleToken, patch: Record<string, unknown>) {
    const { bundleGeneration } = bundleToken;
    await withBundleSwitchReplay(bundleToken, () => api<void>("/api/state/save", {
        method: "POST",
        bundleGeneration,
        body: {
            bundleGeneration,
            state: patch,
        },
    }));
}

export async function saveStatePatch(patch: Record<string, unknown>, bundleToken: BundleToken = captureBundleToken()) {
    if (!isBundleTokenCurrent(bundleToken)) {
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
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const fieldValues = { ...state.fieldValues };
    const checkedOptions = Object.fromEntries(Object.entries(state.checkedOptions).map(([key, selected]) => [
        key,
        [...(selected instanceof Set ? selected : new Set(Array.isArray(selected) ? selected : []))].sort(),
    ]));
    for (const control of allControls(state.manifest ?? {})) {
        if (control.persist === false) {
            delete fieldValues[control.id];
            delete checkedOptions[control.id];
        }
    }
    for (const id of options.removeFieldIDs ?? []) {
        delete fieldValues[id];
    }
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
    if (!isBundleTokenCurrent(bundleToken)) {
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
