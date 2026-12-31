import { configEditorControls, configValueKey, firstPathValue, splitPathList } from "../../../shared/rendering.js";
import { api } from "./api.js";
import { boundFieldKey, configSettingBindings, errorMessage, formatLabel, syncSharedField } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import {
    captureBundleToken,
    createBundleQueue,
    isBundleTokenCurrent,
    persistBundleState,
    withBundleSwitchReplay,
    type BundleToken,
    type PersistBundleStateOptions,
} from "./operations-state.js";
import { clearActionPrecheckCache, clearFileStateCache } from "./operations-data.js";
import { invalidateAfterSettingChange } from "./list-cache.js";
import { askToMoveSettingFolder } from "./workspace-location.js";
import type { ConfigLoadResponse, ConfigSaveResponse, ConfigSetting, ControlSpec } from "../../../shared/types.js";

export async function loadInitialConfigs() {
    const bundle = captureBundleToken();
    for (const control of configEditorControls(state.manifest ?? {})) {
        if (!isBundleTokenCurrent(bundle)) {
            return;
        }
        if (!control.configFile) {
            continue;
        }
        await loadConfig(control, bundle);
    }
}
export async function loadConfig(control: ControlSpec, bundleToken: BundleToken = captureBundleToken()) {
    try {
        const result = await loadConfigIntoState(control, bundleToken);
        if (!result || !isBundleTokenCurrent(bundleToken)) {
            return;
        }
        appendTerminal("config", formatLabel(state.labels.configLoadedFormat, { path: result.path }), result.warnings.join("\n"));
    }
    catch (error) {
        if (!isBundleTokenCurrent(bundleToken)) {
            return;
        }
        appendTerminal("error", formatLabel(state.labels.configLoadErrorFormat, { label: control.label, error: errorMessage(error) }));
    }
}
export async function fieldValueChanged(value: string, control: ControlSpec, bundleToken: BundleToken = captureBundleToken()) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    state.autoFilledFieldIDs.delete(control.id);
    const movable = configSettingBindings(control.id).find((binding) => binding.setting.moveContents === true);
    if (movable) {
        await configSettingChanged(value, movable.setting, movable.control, bundleToken);
        if (isBundleTokenCurrent(bundleToken)) {
            scheduleRender();
        }
        return;
    }
    state.fieldValues[control.id] = value;
    clearActionPrecheckCache();
    const isMulti = control.kind === "path" && control.multiple === true && splitPathList(value).length > 1;
    const configValue = control.kind === "path" && control.multiple === true ? firstPathValue(value) : value;
    await syncBoundConfigSettings(control.id, configValue, isMulti ? {} : { removeFieldIDs: [control.id] }, bundleToken);
}
const enqueueCheckedPersist = createBundleQueue();

export function checkedOptionsChanged(selectedIDs: Set<string>, control: ControlSpec, bundleToken: BundleToken = captureBundleToken()) {
    return checkedOptionGroupsChanged([{ control, selectedIDs }], bundleToken);
}

export function checkedOptionGroupsChanged(
    updates: readonly { control: ControlSpec; selectedIDs: Set<string> }[],
    bundleToken: BundleToken = captureBundleToken(),
) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return Promise.resolve();
    }
    const snapshots = updates.map(({ control, selectedIDs }) => {
        const copy = new Set(selectedIDs);
        state.checkedOptions[control.id] = copy;
        return { control, value: [...copy].sort().join(",") };
    });
    clearActionPrecheckCache();
    const boundUpdates: Array<{ control: ControlSpec; setting: ConfigSetting }> = [];
    const removeCheckedIDs: string[] = [];
    for (const { control, value } of snapshots) {
        const bindings = configSettingBindings(control.id);
        if (bindings.length) {
            removeCheckedIDs.push(control.id);
            for (const binding of bindings) {
                state.configValues[configValueKey(binding.control, binding.setting)] = value;
                boundUpdates.push(binding);
            }
        }
    }
    return enqueueCheckedPersist(bundleToken, async () => {
        for (const binding of boundUpdates) {
            const saved = await saveConfig(binding.control, false, [binding.setting], bundleToken);
            if (!saved || !isBundleTokenCurrent(bundleToken)) {
                return;
            }
        }
        if (!isBundleTokenCurrent(bundleToken)) {
            return;
        }
        await persistBundleState(removeCheckedIDs.length ? { removeCheckedIDs } : {}, bundleToken);
    });
}
async function loadConfigIntoState(control: ControlSpec, bundleToken: BundleToken) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return null;
    }
    const result = await api<ConfigLoadResponse>("/api/config/load", {
        method: "POST",
        bundleGeneration: bundleToken.bundleGeneration,
        body: { controlID: control.id, path: state.configFilePaths[control.id] },
    });
    if (!isBundleTokenCurrent(bundleToken)) {
        return null;
    }
    state.configFilePaths[control.id] = result.path;
    clearActionPrecheckCache();
    for (const setting of control.settings ?? []) {
        const value = (setting.key ? result.values[setting.key] : undefined) ?? setting.value ?? "";
        state.configValues[configValueKey(control, setting)] = value;
        syncSharedField(setting, value);
    }
    return result;
}
async function syncBoundConfigSettings(
    controlID: string,
    value: string,
    removePersistedState: PersistBundleStateOptions,
    bundleToken: BundleToken,
) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const bindings = configSettingBindings(controlID);
    if (!bindings.length) {
        await persistBundleState({}, bundleToken);
        return;
    }
    for (const binding of bindings) {
        if (!isBundleTokenCurrent(bundleToken)) {
            return;
        }
        state.configValues[configValueKey(binding.control, binding.setting)] = value;
        const saved = await saveConfig(binding.control, false, [binding.setting], bundleToken);
        if (!saved || !isBundleTokenCurrent(bundleToken)) {
            return;
        }
    }
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    await persistBundleState(removePersistedState, bundleToken);
}
export async function configSettingChanged(
    value: string,
    setting: ConfigSetting,
    control: ControlSpec,
    bundleToken: BundleToken = captureBundleToken(),
) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const current = String(state.configValues[configValueKey(control, setting)] ?? "");
    if (setting.moveContents === true && current.trim() && value.trim() && current !== value) {
        // The folder's contents may move with it: the user decides, and until then the setting keeps its value.
        askToMoveSettingFolder(control.id, setting.key ?? setting.id, current, value, () => saveSetting(value, setting, control, bundleToken), bundleToken);
        return;
    }
    await saveSetting(value, setting, control, bundleToken);
}
async function saveSetting(value: string, setting: ConfigSetting, control: ControlSpec, bundleToken: BundleToken) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    state.configValues[configValueKey(control, setting)] = value;
    clearActionPrecheckCache();
    const fieldKey = boundFieldKey(setting);
    const saved = await saveConfig(control, false, [setting], bundleToken);
    if (!saved || !isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const isLibraryChange = setting.key === "mygenomes_library" || setting.id === "mygenomes_library";
    const staleSampleFields = isLibraryChange
        ? ["bam_path", "vcf_path", "cfasta_path", "chip_file", "fastq_r1", "fastq_r2"].filter((id) =>
            Object.hasOwn(state.fieldValues, id) && String(state.fieldValues[id] ?? "").trim().length > 0
        )
        : [];
    for (const id of staleSampleFields) {
        delete state.fieldValues[id];
        state.autoFilledFieldIDs.delete(id);
    }
    invalidateAfterSettingChange(setting, [configValueKey(control, setting), ...staleSampleFields]);
    clearFileStateCache();
    if (fieldKey || staleSampleFields.length > 0) {
        if (fieldKey) state.fieldValues[fieldKey] = value;
        scheduleRender();
        const removeFieldIDs = [...(fieldKey ? [fieldKey] : []), ...staleSampleFields];
        await persistBundleState({ removeFieldIDs }, bundleToken);
    } else {
        scheduleRender();
    }
}
const configSaveQueues = new WeakMap<BundleToken["saveContext"], Map<string, Promise<void>>>();

/** Serializes captured config saves (and their 412 replays) per bundle and config target. */
function enqueueConfigSave(
    bundleToken: BundleToken,
    targetKey: string,
    task: () => Promise<boolean>,
): Promise<boolean> {
    if (!isBundleTokenCurrent(bundleToken)) {
        return Promise.resolve(false);
    }
    const targetQueues = configSaveQueues.get(bundleToken.saveContext) ?? new Map<string, Promise<void>>();
    configSaveQueues.set(bundleToken.saveContext, targetQueues);
    const previous = targetQueues.get(targetKey) ?? Promise.resolve();
    const run = previous.then(async () => {
        if (!isBundleTokenCurrent(bundleToken)) {
            return false;
        }
        return task();
    });
    const tail = run.then(
        () => undefined,
        () => undefined,
    );
    targetQueues.set(targetKey, tail);
    void tail.then(() => {
        if (targetQueues.get(targetKey) === tail) {
            targetQueues.delete(targetKey);
        }
    });
    return run;
}

/**
 * Saves `settings` (all of the editor's by default). A change saves only its own setting, so values this
 * window loaded earlier never undo what the CLI or another window saved since.
 */
export function saveConfig(
    control: ControlSpec,
    reportSuccess = false,
    settings = control.settings ?? [],
    bundleToken: BundleToken = captureBundleToken(),
): Promise<boolean> {
    if (!isBundleTokenCurrent(bundleToken)) {
        return Promise.resolve(false);
    }
    const path = state.configFilePaths[control.id];
    const values = Object.fromEntries(
        settings
            .filter((setting) => state.uiMode === "advanced" || setting.advancedOnly !== true)
            .map((setting) => {
                const raw = state.configValues[configValueKey(control, setting)] ?? setting.value ?? "";
                const serialized = setting.kind === "toggle" ? raw === true || raw === "true" : raw;
                return [setting.key, serialized];
            }),
    );
    return enqueueConfigSave(bundleToken, control.id, async () => {
        try {
            const outcome = await withBundleSwitchReplay(bundleToken, () => api<ConfigSaveResponse>("/api/config/save", {
                method: "POST",
                bundleGeneration: bundleToken.bundleGeneration,
                body: { controlID: control.id, path, values },
            }));
            if (outcome.status === "discarded" || !isBundleTokenCurrent(bundleToken)) {
                return false;
            }
            if (outcome.status === "stale") {
                throw outcome.error;
            }
            state.configFilePaths[control.id] = outcome.value.path;
            if (reportSuccess) {
                appendTerminal("config", formatLabel(state.labels.configSavedFormat, { count: outcome.value.keyCount, path: outcome.value.path }));
            }
            return true;
        }
        catch (error) {
            if (!isBundleTokenCurrent(bundleToken)) {
                return false;
            }
            appendTerminal("error", formatLabel(state.labels.configSaveErrorFormat, { label: control.label, error: errorMessage(error) }));
            scheduleRender();
            throw error;
        }
    });
}
