import { interpolate } from "../../../shared/rendering.js";
import type { ActionSpec, CommandContext } from "../../../shared/types.js";
import { invalidateAfterFieldChange } from "./list-cache.js";
import { controlWithID } from "./model.js";
import { fieldValueChanged } from "./operations-config.js";
import { clearFileStateCache } from "./operations-data.js";
import { persistBundleState } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

let selectionUpdates = Promise.resolve();

function updateSelection(update: () => Promise<void>) {
    const pending = selectionUpdates.then(update);
    selectionUpdates = pending.catch(() => {});
    return pending;
}

async function applyFieldValues(values: Record<string, string>) {
    const ids = Object.keys(values);
    for (const [id, value] of Object.entries(values)) {
        const control = controlWithID(id);
        if (control) {
            await fieldValueChanged(value, control);
        } else {
            state.fieldValues[id] = value;
        }
    }
    await persistBundleState();
    invalidateAfterFieldChange(ids);
    clearFileStateCache();
    scheduleRender();
}

/** Sets several fields at once, as the user would one by one: an empty value clears a field. */
export function setFieldValues(values: Record<string, string>) {
    return updateSelection(() => applyFieldValues(values));
}

/** Runs an action's `setFields`, its placeholders read from `context` (a row action's row), then opens its `openPage`. */
export function runSetFieldsAction(action: ActionSpec, context: CommandContext) {
    const values = Object.fromEntries(Object.entries(action.setFields ?? {}).map(([id, value]) => [id, interpolate(value, context).trim()]));
    return updateSelection(async () => {
        if (action.openPage && state.manifest?.pages.some((page) => page.id === action.openPage)) {
            state.activePageID = action.openPage;
        }
        await applyFieldValues(values);
    });
}

/** Clears the manifest's selection (`selection.field` and its `clearFields`). */
export function clearSelection() {
    return updateSelection(async () => {
        const selection = state.manifest?.selection;
        if (selection) {
            await applyFieldValues(Object.fromEntries([selection.field, ...(selection.clearFields ?? [])].map((id) => [id, ""])));
        }
    });
}
