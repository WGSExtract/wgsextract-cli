import { configEditorControls, configValueKey, firstPathValue, splitPathList } from "../../../shared/rendering.js";
import { api } from "./api.js";
import { boundFieldKey, configSettingBindings, errorMessage, formatLabel, syncSharedField } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { persistBundleState, type PersistBundleStateOptions } from "./operations-state.js";
import { clearActionPrecheckCache, clearDataSourceCache, clearFileStateCache, clearStorageSummaryCache } from "./operations-data.js";
import { askToMoveSettingFolder } from "./workspace-location.js";
import type { ConfigLoadResponse, ConfigSaveResponse, ConfigSetting, ControlSpec } from "../../../shared/types.js";

export async function loadInitialConfigs() {
    for (const control of configEditorControls(state.manifest ?? {})) {
        if (!control.configFile) {
            continue;
        }
        await loadConfig(control);
    }
}
export async function loadConfig(control: ControlSpec) {
    try {
        const result = await loadConfigIntoState(control);
        appendTerminal("config", formatLabel(state.labels.configLoadedFormat, { path: result.path }), result.warnings.join("\n"));
    }
    catch (error) {
        appendTerminal("error", formatLabel(state.labels.configLoadErrorFormat, { label: control.label, error: errorMessage(error) }));
    }
}
export async function fieldValueChanged(value: string, control: ControlSpec) {
    state.autoFilledFieldIDs.delete(control.id);
    const movable = configSettingBindings(control.id).find((binding) => binding.setting.moveContents === true);
    if (movable) {
        await configSettingChanged(value, movable.setting, movable.control);
        scheduleRender();
        return;
    }
    state.fieldValues[control.id] = value;
    clearActionPrecheckCache();
    const isMulti = control.kind === "path" && control.multiple === true && splitPathList(value).length > 1;
    const configValue = control.kind === "path" && control.multiple === true ? firstPathValue(value) : value;
    await syncBoundConfigSettings(control.id, configValue, isMulti ? {} : { removeFieldIDs: [control.id] });
}
let checkedPersistQueue: Promise<void> = Promise.resolve();

export function checkedOptionsChanged(selectedIDs: Set<string>, control: ControlSpec) {
    return checkedOptionGroupsChanged([{ control, selectedIDs }]);
}

export function checkedOptionGroupsChanged(updates: readonly { control: ControlSpec; selectedIDs: Set<string> }[]) {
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
    const run = checkedPersistQueue.catch(() => {}).then(async () => {
        for (const binding of boundUpdates) {
            await saveConfig(binding.control, false, [binding.setting]);
        }
        await persistBundleState(removeCheckedIDs.length ? { removeCheckedIDs } : {});
    });
    checkedPersistQueue = run;
    return run;
}
async function loadConfigIntoState(control: ControlSpec) {
    const result = await api<ConfigLoadResponse>("/api/config/load", {
        method: "POST",
        body: { controlID: control.id, path: state.configFilePaths[control.id] },
    });
    state.configFilePaths[control.id] = result.path;
    clearActionPrecheckCache();
    for (const setting of control.settings ?? []) {
        const value = (setting.key ? result.values[setting.key] : undefined) ?? setting.value ?? "";
        state.configValues[configValueKey(control, setting)] = value;
        syncSharedField(setting, value);
    }
    return result;
}
async function syncBoundConfigSettings(controlID: string, value: string, removePersistedState: PersistBundleStateOptions) {
    const bindings = configSettingBindings(controlID);
    if (!bindings.length) {
        await persistBundleState();
        return;
    }
    for (const binding of bindings) {
        state.configValues[configValueKey(binding.control, binding.setting)] = value;
        await saveConfig(binding.control, false, [binding.setting]);
    }
    await persistBundleState(removePersistedState);
}
export async function configSettingChanged(value: string, setting: ConfigSetting, control: ControlSpec) {
    const current = String(state.configValues[configValueKey(control, setting)] ?? "");
    if (setting.moveContents === true && current.trim() && value.trim() && current !== value) {
        // The folder's contents may move with it: the user decides, and until then the setting keeps its value.
        askToMoveSettingFolder(control.id, setting.key ?? setting.id, current, value, () => saveSetting(value, setting, control));
        return;
    }
    await saveSetting(value, setting, control);
}
async function saveSetting(value: string, setting: ConfigSetting, control: ControlSpec) {
    state.configValues[configValueKey(control, setting)] = value;
    clearActionPrecheckCache();
    const fieldKey = boundFieldKey(setting);
    await saveConfig(control, false, [setting]);
    if (fieldKey) {
        state.fieldValues[fieldKey] = value;
        clearDataSourceCache();
        clearFileStateCache();
        scheduleRender();
        await persistBundleState({ removeFieldIDs: [fieldKey] });
    } else {
        clearStorageSummaryCache();
        scheduleRender();
    }
}
/**
 * Saves `settings` (all of the editor's by default). A change saves only its own setting, so values this
 * window loaded earlier never undo what the CLI or another window saved since.
 */
export async function saveConfig(control: ControlSpec, reportSuccess = false, settings = control.settings ?? []) {
    try {
        const values = Object.fromEntries(settings.filter((setting) => state.uiMode === "advanced" || setting.advancedOnly !== true).map((setting) => [setting.key, state.configValues[configValueKey(control, setting)] ?? setting.value ?? ""]));
        const result = await api<ConfigSaveResponse>("/api/config/save", {
            method: "POST",
            body: { controlID: control.id, path: state.configFilePaths[control.id], values },
        });
        state.configFilePaths[control.id] = result.path;
        if (reportSuccess) {
            appendTerminal("config", formatLabel(state.labels.configSavedFormat, { count: result.keyCount, path: result.path }));
        }
    }
    catch (error) {
        appendTerminal("error", formatLabel(state.labels.configSaveErrorFormat, { label: control.label, error: errorMessage(error) }));
        scheduleRender();
        throw error;
    }
}
