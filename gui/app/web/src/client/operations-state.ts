import { api } from "./api.js";
import { state } from "./state.js";

export type PersistBundleStateOptions = {
    removeFieldIDs?: string[];
    removeCheckedIDs?: string[];
};

/** Keep overlapping state saves in order without blocking section toggles. */
let bundleStateSaveQueue = Promise.resolve();

export async function persistBundleState(options: PersistBundleStateOptions = {}) {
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
    const save = bundleStateSaveQueue.then(() => api<void>("/api/state/save", {
        method: "POST",
        body,
    }));
    bundleStateSaveQueue = save.catch(() => undefined);
    await save;
}

/** Keep overlapping section clicks in order without blocking field saves. */
let sectionSaveQueue = Promise.resolve();

export async function persistSectionExpansion(sectionExpansion: Record<string, boolean>) {
    Object.assign(state.sectionExpansion, sectionExpansion);
    const save = sectionSaveQueue.then(() =>
        api<void>("/api/state/save", { body: { state: { sectionExpansion } } }));
    sectionSaveQueue = save.catch(() => undefined);
    await save;
}

export function waitForSectionSaves() {
    return sectionSaveQueue;
}
