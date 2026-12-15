import type { ActionReference, ActionSpec, CommandContext, MissingPrerequisite } from "../../../shared/types.js";
import { api } from "./api.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent, type BundleToken } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

const activePrerequisiteChecks = new WeakMap<BundleToken["saveContext"], number>();

/** What the action needs that isn't installed, from the bundle's prerequisite check; nothing when the check fails. */
export async function missingPrerequisites(context: CommandContext, reference: ActionReference): Promise<MissingPrerequisite[]> {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return [];
    }
    activePrerequisiteChecks.set(bundle.saveContext, (activePrerequisiteChecks.get(bundle.saveContext) ?? 0) + 1);
    state.checkingPrerequisites = true;
    scheduleRender();
    try {
        const result = await api<{ missing?: MissingPrerequisite[] }>("/api/prerequisites", {
            bundleGeneration: bundle.bundleGeneration,
            body: { action: reference, context },
        });
        return result.missing ?? [];
    }
    catch (error) {
        console.warn(`Prerequisite check failed; running the action anyway: ${errorMessage(error)}`);
        return [];
    }
    finally {
        const remaining = Math.max(0, (activePrerequisiteChecks.get(bundle.saveContext) ?? 1) - 1);
        activePrerequisiteChecks.set(bundle.saveContext, remaining);
        if (isBundleTokenCurrent(bundle)) {
            state.checkingPrerequisites = remaining > 0;
            scheduleRender();
        }
    }
}

/**
 * Runs `step` and returns its result, or null when another bundle was loaded meanwhile: the action and context it
 * was started for belong to the old bundle, and the server would resolve the reference against the new one.
 */
export async function inSameBundle<T>(step: () => Promise<T>): Promise<T | null> {
    const manifest = state.manifest;
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return null;
    }
    const result = await step();
    return state.manifest === manifest && isBundleTokenCurrent(bundle) ? result : null;
}

/**
 * Whether the action may run now: true when it needs nothing that is missing. Otherwise it is held back and the
 * prerequisites dialog asks the user to install what it needs, or to cancel. False, with no dialog, when another
 * bundle was loaded during the check.
 */
export async function prerequisitesInstalled(
    action: ActionSpec,
    context: CommandContext,
    reference: ActionReference,
    rerunOptions: { skipExistingCheck?: boolean; forceRerun?: boolean } = {},
): Promise<boolean> {
    const missing = await inSameBundle(() => missingPrerequisites(context, reference));
    if (!missing) {
        return false;
    }
    if (missing.length === 0) {
        return true;
    }
    state.pendingPrerequisites = { action, reference, context, missing, stillMissing: false, ...rerunOptions };
    scheduleRender();
    return false;
}
