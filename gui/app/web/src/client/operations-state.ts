import { api } from "./api.js";
import { state } from "./state.js";

export type PersistBundleStateOptions = {
    removeFieldIDs?: string[];
    removeCheckedIDs?: string[];
};

/** Keep overlapping state saves in order without blocking section toggles. */
let bundleStateSaveQueue = Promise.resolve();
/** Keep overlapping section clicks in order without blocking field saves. */
let sectionSaveQueue = Promise.resolve();
let stateSaveRevision = 0;
let bundleSwitchInFlight = 0;

/**
 * Drops queued old-bundle state saves and suppresses new saves while switching bundles.
 * Already-in-flight state saves are not awaited so a held request cannot deadlock bundle loading.
 */
export function blockStateSavesDuringBundleSwitch() {
    bundleSwitchInFlight++;
    stateSaveRevision++;
    bundleStateSaveQueue = Promise.resolve();
    return () => {
        bundleSwitchInFlight--;
        stateSaveRevision++;
    };
}

export async function persistBundleState(options: PersistBundleStateOptions = {}) {
    if (bundleSwitchInFlight > 0) {
        return;
    }
    const revision = stateSaveRevision;
    const bundleRoot = state.bundleRootPath;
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
    const body = {
        state: {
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
        },
    };
    const save = bundleStateSaveQueue.then(() => {
        if (bundleSwitchInFlight > 0 || revision !== stateSaveRevision || state.bundleRootPath !== bundleRoot) {
            return;
        }
        return api<void>("/api/state/save", {
            method: "POST",
            body,
        });
    });
    bundleStateSaveQueue = save.catch(() => undefined);
    await save;
}

export async function persistSectionExpansion(sectionExpansion: Record<string, boolean>) {
    if (bundleSwitchInFlight > 0) {
        return;
    }
    Object.assign(state.sectionExpansion, sectionExpansion);
    const save = sectionSaveQueue.then(() =>
        api<void>("/api/state/save", { body: { state: { sectionExpansion } } }));
    sectionSaveQueue = save.catch(() => undefined);
    await save;
}

export function waitForSectionSaves() {
    return sectionSaveQueue;
}
