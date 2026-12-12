import { readFile } from "node:fs/promises";
import { allControls, configEditorControls, firstPathValue, nonPersistedControlIDs, persistsFieldValue, splitPathList } from "../../../shared/rendering.js";
import type { BundleManifest, ConfigSetting, ControlSpec, StringMap, ValueMap } from "../../../shared/types.js";
import { writeFileAtomically } from "./atomic-file.js";
import type { BundleState } from "./bundle-state.js";
import { loadedSettingValue, settingKey, typedSettingValue } from "./config-settings.js";
import { parseConfigToml as parseToml, readOptionalFlatToml, serializeConfigToml as serializeToml } from "./config-toml.js";
import { errnoCode } from "./errors.js";
import { configPath, expandWorkspaceToken, isPreviousConfigPath } from "./paths.js";
import { withSettingsFileLock } from "./settings-lock.js";
import { withWorkspaceUse } from "./workspace-activity.js";

export function initialConfigFilePaths(manifest: BundleManifest, bundleState: Pick<BundleState, "configFilePaths">, bundleRoot: string): StringMap {
    return Object.fromEntries(configEditorControls(manifest).flatMap((control) => {
        if (!control.configFile) {
            return [];
        }
        const persistedPath = bundleState.configFilePaths?.[control.id];
        const defaultPath = control.configFile.path;
        return [[
            control.id,
            persistedPath && !isPreviousConfigPath(control, persistedPath, bundleRoot) && isAllowedConfigPath(control, persistedPath, bundleRoot)
                ? persistedPath
                : defaultPath,
        ]];
    }));
}
function isAllowedConfigPath(control: ControlSpec, requestedPath: string, bundleRoot: string) {
    try {
        configPath(control, requestedPath, bundleRoot);
        return true;
    }
    catch {
        return false;
    }
}

export async function initialConfigValues(manifest: BundleManifest, configFilePaths: StringMap, bundleRoot: string, warnings: string[] = []): Promise<ValueMap> {
    const values: ValueMap = Object.fromEntries(configEditorControls(manifest).flatMap((control) => (control.settings ?? []).map((setting) => [`${control.id}.${setting.id}`, setting.value ?? ""])));
    for (const control of configEditorControls(manifest)) {
        const requestedPath = configFilePaths[control.id];
        if (!control.configFile || !requestedPath)
            continue;
        try {
            const fileValues = parseToml(await readFile(configPath(control, requestedPath, bundleRoot), "utf8"));
            for (const setting of control.settings ?? []) {
                const fileValue = fileValues[settingKey(setting)];
                if (fileValue != null) {
                    values[`${control.id}.${setting.id}`] = loadedSettingValue(setting, fileValue, warnings);
                }
            }
        }
        catch (error) {
            if (errnoCode(error) !== "ENOENT")
                throw error;
        }
    }
    return values;
}

export function initialFieldValues(manifest: BundleManifest, configValues: ValueMap, bundleState: Pick<BundleState, "fieldValues">): ValueMap {
    const nonPersisted = nonPersistedControlIDs(manifest);
    const values: ValueMap = Object.fromEntries(allControls(manifest)
        .filter((control) => persistsFieldValue(control.kind))
        .map((control) => [control.id, control.value ?? ""]));
    for (const control of allControls(manifest).filter((control) => persistsFieldValue(control.kind) && !nonPersisted.has(control.id))) {
        const persisted = bundleState.fieldValues?.[control.id];
        if (!configSettingBindings(manifest, control.id).length && persisted != null) {
            values[control.id] = persisted;
        }
    }
    for (const control of configEditorControls(manifest)) {
        for (const setting of control.settings ?? []) {
            const value = configValues[`${control.id}.${setting.id}`] ?? setting.value ?? "";
            if (Object.hasOwn(values, settingKey(setting)))
                values[settingKey(setting)] = value;
            if (Object.hasOwn(values, setting.id))
                values[setting.id] = value;
        }
    }
    // Preserve persisted multi-file lists when config.toml holds their matching primary (first) file.
    for (const control of allControls(manifest).filter((candidate) => candidate.kind === "path" && candidate.multiple === true && !nonPersisted.has(candidate.id))) {
        const persisted = bundleState.fieldValues?.[control.id];
        if (splitPathList(persisted).length > 1) {
            const current = String(values[control.id] ?? "").trim();
            if (!current || firstPathValue(persisted) === current) {
                values[control.id] = persisted;
            }
        }
    }
    return values;
}
export function initialCheckedOptions(
    manifest: BundleManifest,
    configValues: ValueMap,
    bundleState: Pick<BundleState, "checkedOptions"> & Partial<Pick<BundleState, "fieldValues">>,
): Record<string, string[]> {
    const nonPersisted = nonPersistedControlIDs(manifest);
    const values: Record<string, string[]> = {};
    for (const control of allControls(manifest).filter((candidate) => candidate.kind === "checkboxGroup")) {
        const declared = control.options ?? [];
        const validOptionIDs = new Set(declared.map((option) => option.id));
        const defaults = declared.filter((option) => option.selected).map((option) => option.id);
        const filterValid = (items: string[]) => {
            const filtered = validOptionIDs.size > 0 ? items.filter((id) => validOptionIDs.has(id)) : items;
            return items.length > 0 && filtered.length === 0 ? defaults : filtered;
        };
        const binding = configSettingBindings(manifest, control.id)[0];
        const savedLegacyField = !nonPersisted.has(control.id) ? bundleState.fieldValues?.[control.id] : undefined;
        const legacyItems = typeof savedLegacyField === "string"
            ? savedLegacyField.split(",").map((item) => item.trim()).filter(Boolean)
            : [];
        if (binding) {
            const configValue = configValues[`${binding.control.id}.${binding.setting.id}`] ?? binding.setting.value ?? "";
            values[control.id] = filterValid(String(configValue)
                .split(",")
                .map((item) => item.trim())
                .filter(Boolean));
        }
        else if (!nonPersisted.has(control.id) && bundleState.checkedOptions?.[control.id]) {
            values[control.id] = filterValid(bundleState.checkedOptions[control.id] ?? []);
        }
        else if (legacyItems.length > 0) {
            values[control.id] = filterValid(legacyItems);
        }
        else {
            values[control.id] = defaults;
        }
    }
    return values;
}
export function configSettingBindings(manifest: BundleManifest, fieldID: string): Array<{ control: ControlSpec; setting: ConfigSetting }> {
    return configEditorControls(manifest).flatMap((control) => (control.settings ?? [])
        .filter((setting) => setting.id === fieldID || setting.key === fieldID)
        .map((setting) => ({ control, setting })));
}
export async function loadConfig(control: ControlSpec, requestedPath: string | undefined, bundleRoot: string) {
    return loadConfigAtPath(control, configPath(control, requestedPath, bundleRoot));
}
type SettingTables = Readonly<Record<string, string>>;

function configTable(value: unknown): Record<string, unknown> | undefined {
    if (value === null || typeof value !== "object") return undefined;
    const prototype: unknown = Object.getPrototypeOf(value);
    return prototype === null || prototype === Object.prototype ? Object.fromEntries(Object.entries(value)) : undefined;
}

export async function loadConfigAtPath(control: ControlSpec, filePath: string, tables: SettingTables = {}) {
    const warnings: string[] = [];
    let values: Record<string, unknown> = {};
    try {
        values = parseToml(await readFile(filePath, "utf8"));
    }
    catch (error) {
        if (errnoCode(error) !== "ENOENT") {
            throw error;
        }
    }
    const loadedValues = Object.fromEntries((control.settings ?? []).map((setting) => {
        const key = settingKey(setting);
        const table = Object.hasOwn(tables, key) ? tables[key] : undefined;
        const value = table ? configTable(values[table])?.[key] : values[key];
        return [key, loadedSettingValue(setting, value ?? setting.value ?? "", warnings)];
    }));
    return {
        path: filePath,
        values: loadedValues,
        warnings,
    };
}
export async function saveConfig(control: ControlSpec, requestedPath: string | undefined, values: Readonly<Record<string, unknown>>, bundleRoot: string) {
    return withWorkspaceUse(() => saveConfigAtPath(control, configPath(control, requestedPath, bundleRoot), values, bundleRoot));
}
/** The caller must resolve and check the target under the workspace guard. */
export async function saveConfigAtPath(
    control: ControlSpec,
    filePath: string,
    values: Readonly<Record<string, unknown>>,
    bundleRoot: string,
    checkTarget?: (target: string) => Promise<void>,
    tables: SettingTables = {},
) {
    const byKey: Record<string, unknown> = {};
    for (const setting of control.settings ?? []) {
        const key = settingKey(setting);
        if (![key, setting.id, `${control.id}.${setting.id}`].some((name) => Object.hasOwn(values, name))) {
            continue;
        }
        const value = typedSettingValue(
            setting,
            values[key] ?? values[setting.id] ?? values[`${control.id}.${setting.id}`] ?? setting.value ?? "",
        );
        // The CLI reads this file too, and knows only real paths.
        byKey[key] = setting.kind === "path" && typeof value === "string" ? expandWorkspaceToken(value, bundleRoot) : value;
    }
    // The CLI and other windows save this file too, including settings the editor doesn't show: merge into
    // what is there now, under the lock they all take.
    await withSettingsFileLock(filePath, async (target) => {
        await checkTarget?.(target);
        const existing = await readOptionalFlatToml(target) ?? {};
        // Remove former names only when the editor owns their canonical setting.
        if (Object.hasOwn(byKey, "mygenomes_library")) {
            delete existing.dataset_library;
            delete existing.genome_library;
        }
        for (const [key, value] of Object.entries(byKey)) {
            const table = Object.hasOwn(tables, key) ? tables[key] : undefined;
            if (!table) existing[key] = value;
            else {
                const nested = configTable(existing[table]);
                if (!nested && Object.hasOwn(existing, table)) throw new Error(`Invalid settings table: ${table}`);
                existing[table] = { ...nested, [key]: value };
            }
        }
        await writeFileAtomically(target, serializeToml(existing));
    });
    return { path: filePath, keyCount: Object.keys(byKey).length };
}
