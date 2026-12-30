import { allControls, configEditorControls } from "./rendering-controls.js";
import { lastResultDocumentPlaceholders } from "./last-result-documents.js";
import { currentSetupPlatform, setupStepsForPlatform } from "./setup-platforms.js";
import { basicModeHiddenInputs, controlDefaultValue, normalizeUIMode } from "./ui-mode.js";
import type { BundleManifest, CommandContext, Labels, LastResultDocumentPaths, LooseRecord, SetupRun, StateValue, StringMap, ValueMap } from "./types.js";

type CheckedOptionsInput = Record<string, Set<string> | string[] | string | null | undefined>;
type StateLike = {
    fieldValues?: ValueMap;
    checkedOptions?: CheckedOptionsInput;
    configValues?: ValueMap;
    bundleRootPath?: string;
    usersWorkspacePath?: string;
    manifest?: BundleManifest | null;
    homePath?: string;
    lastResultDocumentPaths?: LastResultDocumentPaths;
    uiMode?: unknown;
    setupRun?: SetupRun | null;
    cliRuntimeReady?: boolean;
    cliRuntimeError?: string | undefined;
} & LooseRecord;

export function commandContextFromState(state: StateLike, rowValues: ValueMap = {}, sectionValues: ValueMap = {}): CommandContext {
    const { fieldValues, checkedOptions, configValues } = valuesForUIMode(state);
    const context: CommandContext = {
        setupReady: !state.cliRuntimeError && (!setupStepsForPlatform(state.manifest?.setup?.steps ?? []).length || state.setupRun?.status === "ok" || state.setupRun?.status === "warning" || (!state.setupRun && state.cliRuntimeReady === true)),
        uiMode: normalizeUIMode(state.uiMode),
        fieldValues: { ...fieldValues, ...sectionValues },
        checkedOptions,
        configValues: { ...configValues, ...fieldValues, ...sectionValues },
        rowValues,
        placeholderLabels: placeholderLabelsFromManifest(state.manifest),
        multiPathControls: multiPathControlsFromManifest(state.manifest),
    };
    if (state.bundleRootPath != null) {
        context.bundleRootPath = state.bundleRootPath;
    }
    if (state.usersWorkspacePath) {
        context.usersWorkspacePath = state.usersWorkspacePath;
    }
    if (state.homePath != null) {
        context.homePath = state.homePath;
    }
    if (state.lastResultDocumentPaths != null) {
        context.lastResultDocumentPaths = state.lastResultDocumentPaths;
    }
    return context;
}
/** Basic mode runs commands with the controls it hides at their defaults, and the options it hides unchecked. */
function valuesForUIMode(state: StateLike): { fieldValues: ValueMap; checkedOptions: StringMap; configValues: ValueMap } {
    const fieldValues: ValueMap = { ...(state.fieldValues ?? {}) };
    const configValues: ValueMap = { ...(state.configValues ?? {}) };
    const checked: CheckedOptionsInput = { ...(state.checkedOptions ?? {}) };
    if (state.manifest) {
        for (const control of allControls(state.manifest)) {
            const allowsEmpty = (control.options ?? []).some((option) => option.id === "");
            if (
                (control.kind === "dropdown" || control.kind === "radio") &&
                (fieldValues[control.id] == null || (fieldValues[control.id] === "" && !allowsEmpty))
            ) {
                const def = controlDefaultValue(control);
                if (def) {
                    fieldValues[control.id] = def;
                }
            } else if (control.kind === "text" && fieldValues[control.id] == null) {
                const def = controlDefaultValue(control);
                if (def) {
                    fieldValues[control.id] = def;
                }
            }
            if (control.kind === "checkboxGroup") {
                const locked = (control.options ?? []).filter((option) => option.locked === true).map((option) => option.id);
                if (locked.length > 0) {
                    const current = checked[control.id];
                    const existing = current instanceof Set || Array.isArray(current)
                        ? normalizeSelectedIDs(current)
                        : typeof current === "string"
                            ? current.split(",").map((item) => item.trim()).filter(Boolean)
                            : [];
                    checked[control.id] = [...new Set([...locked, ...existing])];
                }
            }
        }
    }
    if (normalizeUIMode(state.uiMode) === "basic" && state.manifest) {
        const hidden = basicModeHiddenInputs(state.manifest);
        for (const [id, control] of hidden.controls) {
            if (control.kind === "checkboxGroup") {
                checked[id] = (control.options ?? []).filter((option) => option.selected).map((option) => option.id);
            }
            // Paths say where files are, not how a command runs, so a hidden one (the Reference Library) still applies.
            else if (control.kind !== "path" && Object.hasOwn(fieldValues, id)) {
                fieldValues[id] = controlDefaultValue(control);
            }
        }
        for (const [id, hiddenOptions] of hidden.options) {
            const selected = checked[id];
            if (selected instanceof Set || Array.isArray(selected)) {
                checked[id] = normalizeSelectedIDs(selected).filter((option) => !hiddenOptions.has(option));
            }
            if (typeof fieldValues[id] === "string" && hiddenOptions.has(fieldValues[id])) {
                const control = allControls(state.manifest).find((item) => item.id === id);
                const visibleFallback = control
                    ? (controlDefaultValue(control) && !hiddenOptions.has(controlDefaultValue(control))
                        ? controlDefaultValue(control)
                        : (control.options ?? []).find((option) => !hiddenOptions.has(option.id))?.id ?? "")
                    : "";
                fieldValues[id] = visibleFallback;
            }
        }
        for (const control of configEditorControls(state.manifest)) {
            for (const setting of control.settings ?? []) {
                if (setting.advancedOnly !== true) {
                    continue;
                }
                for (const name of new Set([setting.id, setting.key ?? setting.id])) {
                    fieldValues[name] = "";
                    configValues[name] = "";
                    configValues[`${control.id}.${name}`] = "";
                    if (Object.hasOwn(checked, name)) {
                        checked[name] = [];
                    }
                }
            }
        }
    }
    return { fieldValues, checkedOptions: checkedOptionsForContext(checked), configValues };
}
function placeholderLabelsFromManifest(manifest: BundleManifest | null | undefined): Labels {
    const labels: Labels = {};
    for (const control of allControls(manifest ?? {})) {
        if (control.label) {
            labels[control.id] = control.label;
        }
        for (const setting of control.settings ?? []) {
            if (!setting.label) {
                continue;
            }
            labels[setting.id] = setting.label;
            if (setting.key) {
                labels[setting.key] = setting.label;
                labels[`${control.id}.${setting.key}`] = setting.label;
            }
            labels[`${control.id}.${setting.id}`] = setting.label;
        }
    }
    return labels;
}

export function multiPathControlsFromManifest(manifest: BundleManifest | null | undefined): string[] {
    const ids = new Set<string>();
    for (const control of allControls(manifest ?? {})) {
        if (control.kind === "path" && control.multiple === true) {
            ids.add(control.id);
        }
    }
    return [...ids];
}

function isMultiPathControl(context: CommandContext, placeholder: string): boolean {
    return Array.isArray(context.multiPathControls) && context.multiPathControls.includes(placeholder);
}

export function splitPathList(value: unknown): string[] {
    if (Array.isArray(value)) {
        return value.map((item) => String(item ?? "").trim()).filter(Boolean);
    }
    return String(value ?? "")
        .split(/\r?\n/)
        .map((item) => item.trim())
        .filter(Boolean);
}

export function firstPathValue(value: unknown): string {
    return splitPathList(value)[0] ?? "";
}

export function contextPathList(context: CommandContext, placeholder: string): string[] | undefined {
    if (placeholder.endsWith(".all")) {
        const base = placeholder.slice(0, -4);
        const raw = rawContextValue(context, base);
        return splitPathList(raw);
    }
    if (placeholder.endsWith(".extra")) {
        const base = placeholder.slice(0, -6);
        const raw = rawContextValue(context, base);
        return splitPathList(raw).slice(1);
    }
    return undefined;
}

function rawContextValue(context: CommandContext, placeholder: string): StateValue {
    if (placeholder.startsWith("row.")) {
        return context.rowValues?.[placeholder.slice(4)];
    }
    if (placeholder.startsWith("config.")) {
        return context.configValues?.[placeholder.slice(7)];
    }
    return (context.rowValues?.[placeholder] ??
        context.checkedOptions?.[placeholder] ??
        context.fieldValues?.[placeholder] ??
        context.configValues?.[placeholder]);
}

export function selectedPathField(context: CommandContext, selector: string): string | undefined {
    const field = String(context.fieldValues?.[selector] ?? "");
    return /^[\w-]+$/.test(field) ? field : undefined;
}

export function contextValue(context: CommandContext, placeholder: string): StateValue {
    if (placeholder.startsWith("selectedPath.")) {
        const [, selector, property, option, valueField, extra] = placeholder.split(".");
        const field = selector && selectedPathField(context, selector);
        if (field && property == null) return contextValue(context, field);
        if (field && (property === "pathExtension" || property === "microarrayMissingY" || property === "microarrayMissingMt") && option == null) {
            return computedFileStateValue(context, `${field}.${property}`);
        }
        if (field && property === "for" && field === option && valueField && extra == null) {
            return rawContextValue(context, valueField);
        }
        return undefined;
    }
    if (placeholder === "setupReady") {
        return context.setupReady ? "true" : "false";
    }
    if (placeholder === "uiMode") {
        return normalizeUIMode(context.uiMode);
    }
    if (placeholder === "bundleRoot" || placeholder === "bundleWorkspace") {
        return context.bundleRootPath;
    }
    if (placeholder === "usersWorkspace") {
        return context.usersWorkspacePath || context.bundleRootPath;
    }
    if (placeholder === "home") {
        return context.homePath;
    }
    if (placeholder === "hostPlatform") {
        return currentSetupPlatform();
    }
    if (placeholder === lastResultDocumentPlaceholders.last) {
        return context.lastResultDocumentPaths?.last;
    }
    if (placeholder === lastResultDocumentPlaceholders.lastFailed) {
        return context.lastResultDocumentPaths?.lastFailed;
    }
    if (placeholder.startsWith("row.")) {
        return context.rowValues?.[placeholder.slice(4)];
    }
    if (placeholder.startsWith("config.")) {
        return context.configValues?.[placeholder.slice(7)];
    }
    const pathList = contextPathList(context, placeholder);
    if (pathList !== undefined) {
        return pathList.join("\n");
    }
    const computed = computedFileStateValue(context, placeholder);
    if (computed != null) {
        return computed;
    }
    const value = rawContextValue(context, placeholder);
    if (typeof value === "string" && value.includes("\n") && isMultiPathControl(context, placeholder)) {
        return firstPathValue(value);
    }
    return value;
}

export function checkedOptionsForContext(checkedOptions: CheckedOptionsInput): StringMap {
    return Object.fromEntries(Object.entries(checkedOptions).map(([key, selected]) => [
        key,
        selected instanceof Set || Array.isArray(selected)
            ? normalizeSelectedIDs(selected).sort().join(",")
            : selected == null
                ? ""
                : String(selected),
    ]));
}
export function normalizeSelectedIDs(value: Set<unknown> | unknown[] | unknown): string[] {
    if (value instanceof Set) {
        return [...value].map(String);
    }
    if (Array.isArray(value)) {
        return value.map(String);
    }
    return String(value ?? "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
}

function computedFileStateValue(context: CommandContext, placeholder: string): StateValue {
    const separator = placeholder.lastIndexOf(".");
    if (separator <= 0 || separator >= placeholder.length - 1) {
        return undefined;
    }
    const fieldID = placeholder.slice(0, separator);
    const property = placeholder.slice(separator + 1);
    const rawPath = firstPathValue(context.fieldValues?.[fieldID] ?? context.configValues?.[fieldID]);
    const serverComputed = context.fileStateValues?.[placeholder];
    if (serverComputed != null) {
        return serverComputed;
    }
    switch (property) {
        case "pathExtension": {
            const name = String(rawPath ?? "").split(/[\\/]/).pop() ?? "";
            const dot = name.lastIndexOf(".");
            return dot >= 0 ? name.slice(dot + 1).toLowerCase() : "";
        }
        default:
            return undefined;
    }
}
