import { interpolate } from "../../../shared/rendering.js";
import type { ActionSpec, CommandContext } from "../../../shared/types.js";
import { invalidateAfterFieldChange } from "./list-cache.js";
import { controlWithID } from "./model.js";
import { fieldValueChanged } from "./operations-config.js";
import { clearFileStateCache } from "./operations-data.js";
import {
    captureBundleToken,
    createBundleQueue,
    isBundleTokenCurrent,
    persistBundleState,
    type BundleToken,
} from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

const enqueueSelectionUpdate = createBundleQueue();

async function applyFieldValues(values: Record<string, string>, bundleToken: BundleToken) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const ids = Object.keys(values);
    for (const [id, value] of Object.entries(values)) {
        if (!isBundleTokenCurrent(bundleToken)) {
            return;
        }
        const control = controlWithID(id);
        if (control) {
            await fieldValueChanged(value, control, bundleToken);
        } else {
            state.fieldValues[id] = value;
        }
    }
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    await persistBundleState({}, bundleToken);
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    invalidateAfterFieldChange(ids);
    clearFileStateCache();
    scheduleRender();
}

/** Sets several fields at once, as the user would one by one: an empty value clears a field. */
export function setFieldValues(values: Record<string, string>, bundleToken: BundleToken = captureBundleToken()) {
    return enqueueSelectionUpdate(bundleToken, () => applyFieldValues(values, bundleToken));
}

/** Runs an action's `setFields`, its placeholders read from `context` (a row action's row), then opens its `openPage`. */
export function runSetFieldsAction(action: ActionSpec, context: CommandContext, bundleToken: BundleToken = captureBundleToken()) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return Promise.resolve();
    }
    const values = Object.fromEntries(Object.entries(action.setFields ?? {}).map(([id, value]) => [id, interpolate(value, context).trim()]));
    return enqueueSelectionUpdate(bundleToken, async () => {
        if (action.openPage && state.manifest?.pages.some((page) => page.id === action.openPage)) {
            state.activePageID = action.openPage;
        }
        await applyFieldValues(values, bundleToken);
    });
}

/** Clears the manifest's selection (`selection.field` and its `clearFields`). */
export function clearSelection(bundleToken: BundleToken = captureBundleToken()) {
    return enqueueSelectionUpdate(bundleToken, async () => {
        const selection = state.manifest?.selection;
        if (selection) {
            await applyFieldValues(Object.fromEntries([selection.field, ...(selection.clearFields ?? [])].map((id) => [id, ""])), bundleToken);
        }
    });
}
