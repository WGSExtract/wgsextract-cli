import { buildClassicLocalizationLabels } from "./classic-labels.gen.js";
import type { ActionSpec, BundleManifest, BundlePage, ConfigSetting, ControlOption, ControlSpec, PageSection, RowTagSpec, StringMap } from "./types.js";

export function parseTomlStrings(text: string): StringMap {
    const values: StringMap = {};
    const lines = text.split(/\r?\n/);
    let index = 0;
    while (index < lines.length) {
        const rawLine = lines[index] ?? "";
        const lineNumber = index + 1;
        const line = rawLine.trim();
        index += 1;
        if (!line || line.startsWith("#")) {
            continue;
        }
        if (line.startsWith("[") && line.endsWith("]")) {
            throw new Error(`Invalid localization TOML at line ${lineNumber}: ${rawLine}`);
        }
        const equals = findUnescapedEquals(line);
        if (equals < 0) {
            throw new Error(`Invalid localization TOML at line ${lineNumber}: ${rawLine}`);
        }
        const key = unquoteKey(line.slice(0, equals).trim());
        let rawValue = line.slice(equals + 1).trimStart();
        if (rawValue.startsWith('"""')) {
            rawValue = rawValue.slice(3);
            const collected: string[] = [];
            const sameLineEnd = rawValue.indexOf('"""');
            if (sameLineEnd >= 0) {
                collected.push(rawValue.slice(0, sameLineEnd));
            }
            else {
                collected.push(rawValue);
                let foundEnd = false;
                while (index < lines.length) {
                    const nextLine = lines[index] ?? "";
                    index += 1;
                    const end = nextLine.indexOf('"""');
                    if (end >= 0) {
                        collected.push(nextLine.slice(0, end));
                        foundEnd = true;
                        break;
                    }
                    collected.push(nextLine);
                }
                if (!foundEnd) {
                    throw new Error(`Unterminated multiline localization string: ${key}`);
                }
            }
            if (collected[0] === "") {
                collected.shift();
            }
            if (collected[collected.length - 1] === "") {
                collected.pop();
            }
            values[key] = collected.join("\n");
            continue;
        }
        if (!rawValue.startsWith('"')) {
            throw new Error(`Invalid localization TOML at line ${lineNumber}: ${rawLine}`);
        }
        const closing = findClosingQuote(rawValue);
        if (closing < 0) {
            throw new Error(`Invalid localization TOML at line ${lineNumber}: ${rawLine}`);
        }
        const trailing = rawValue.slice(closing + 1).trim();
        if (trailing && !trailing.startsWith("#")) {
            throw new Error(`Invalid localization TOML at line ${lineNumber}: ${rawLine}`);
        }
        values[key] = unescapeTomlString(rawValue.slice(1, closing));
    }
    return values;
}
export function parseTomlStringValue(text: string, requestedKey: string): string | undefined {
    for (const rawLine of text.split(/\r?\n/)) {
        const line = rawLine.trim();
        if (!line || line.startsWith("#") || line.startsWith("[") && line.endsWith("]")) {
            continue;
        }
        const equals = findUnescapedEquals(line);
        if (equals < 0) {
            continue;
        }
        const key = unquoteKey(line.slice(0, equals).trim());
        if (key !== requestedKey) {
            continue;
        }
        const rawValue = line.slice(equals + 1).trimStart();
        const booleanMatch = /^(true|false)(?:\s*(?:#.*)?)$/.exec(rawValue);
        if (booleanMatch) {
            return booleanMatch[1];
        }
        if (!rawValue.startsWith('"') || rawValue.startsWith('"""')) {
            return undefined;
        }
        const closing = findClosingQuote(rawValue);
        if (closing < 0) {
            return undefined;
        }
        const trailing = rawValue.slice(closing + 1).trim();
        if (trailing && !trailing.startsWith("#")) {
            return undefined;
        }
        return unescapeTomlString(rawValue.slice(1, closing));
    }
    return undefined;
}
export function mergeTables(...tables: Array<StringMap | undefined | null>): StringMap {
    return Object.assign({}, ...tables.filter(Boolean));
}
export function isDesktopStringKey(key: string) {
    return key.startsWith("app.desktop.") || key.startsWith("app.update.");
}
export function localizationLabels(table: StringMap = {}) {
    return buildClassicLocalizationLabels(table, layoutDirection(table["language.layoutDirection"]), isDesktopStringKey);
}
export function localizeManifest(rawManifest: BundleManifest, table: StringMap = {}): BundleManifest {
    const manifest = localizeFields(structuredClone(rawManifest), table, ["displayName", "summary"]);
    manifest.setup = manifest.setup ?? { steps: [] };
    manifest.setup.steps = (manifest.setup.steps ?? []).map((step) => localizeFields(step, table, ["label"]));
    manifest.exitCodeReference = (manifest.exitCodeReference ?? []).map((entry) => localizeFields(entry, table, ["title", "summary"]));
    manifest.pages = (manifest.pages ?? []).map((page) => localizePage(page, table));
    if (manifest.selection) {
        manifest.selection = localizeFields(manifest.selection, table, ["tooltip", "clearTitle"]);
    }
    if (manifest.prerequisites?.kindLabels) {
        manifest.prerequisites.kindLabels = mapValues(manifest.prerequisites.kindLabels, (value) => localizedText(String(value), table));
    }
    return manifest;
}
function localizePage(page: BundlePage, table: StringMap): BundlePage {
    return {
        ...localizeFields(page, table, ["title", "summary", "headerTitle", "sidebarGroup", "tabGroupTitle"]),
        sections: (page.sections ?? []).map((section) => localizeSection(section, table)),
    };
}
function localizeSection(section: PageSection, table: StringMap): PageSection {
    return {
        ...localizeFields(section, table, ["title", "subtitle"]),
        controls: (section.controls ?? []).map((control) => localizeControl(control, table)),
        actions: (section.actions ?? []).map((action) => localizeAction(action, table)),
    };
}
function localizeControl(control: ControlSpec, table: StringMap): ControlSpec {
    const localizedControl: ControlSpec = {
        ...localizeFields(control, table, ["label", "placeholder", "tooltip", "emptyText", "rowHeader", "installTooltip", "missingTooltip", "unavailableTooltip"]),
        options: (control.options ?? []).map((option) => localizeOption(option, table)),
        columns: (control.columns ?? []).map((column) => localizeFields(column, table, ["title", "tooltip"])),
        rows: (control.rows ?? []).map((row) => localizeRow(row, table)),
        items: (control.items ?? []).map((item) => ({
            ...item,
            values: mapValues(recordValue(item.values) ?? item, (value) => localizedText(String(value), table)),
        })),
        rowActions: (control.rowActions ?? []).map((action) => localizeAction(action, table)),
        ...(control.hideRows && typeof control.hideRows === "object"
            ? { hideRows: localizeFields(control.hideRows as Record<string, unknown>, table, ["label", "tooltip"]) }
            : {}),
        ...(Array.isArray(control.tabs)
            ? { tabs: control.tabs.map((tab) => localizeFields(tab, table, ["label"])) }
            : {}),
        ...(control.groupBy && typeof control.groupBy === "object"
            ? {
                groupBy: {
                    ...control.groupBy,
                    ...(control.groupBy.labels ? { labels: mapValues(control.groupBy.labels, (value) => localizedText(String(value), table)) } : {}),
                },
            }
            : {}),
        settings: (control.settings ?? []).map((setting) => localizeSetting(setting, table)),
        ...(Array.isArray(control.footnotes)
            ? { footnotes: (control.footnotes as Record<string, unknown>[]).map((note) => localizeFields(note, table, ["text"])) }
            : {}),
    };
    if (control.rowTemplate) {
        localizedControl.rowTemplate = localizeRow(control.rowTemplate, table);
    }
    return localizedControl;
}
function localizeRow<Row extends { tags?: RowTagSpec[] | undefined }>(row: Row, table: StringMap): Row {
    return {
        ...localizeFields(row, table, ["title", "status", "tooltip"]),
        tags: (row.tags ?? []).map((tag) => localizeFields(tag, table, ["title"])),
    };
}
function localizeAction(action: ActionSpec, table: StringMap): ActionSpec {
    const localizedAction = localizeFields(action, table, ["title", "advancedTitle", "tooltip", "disabledTooltip"]);
    if (action.confirm) {
        localizedAction.confirm = localizeFields(action.confirm, table, ["title", "message", "confirmButtonTitle", "cancelButtonTitle", "requiredText", "prompt"]);
    }
    return localizedAction;
}
function localizeSetting(setting: ConfigSetting, table: StringMap): ConfigSetting {
    return {
        ...localizeFields(setting, table, ["label", "placeholder", "tooltip"]),
        options: (setting.options ?? []).map((option) => localizeOption(option, table)),
    };
}
function localizeOption(option: ControlOption, table: StringMap): ControlOption {
    return localizeFields(option, table, ["title", "tooltip", "description", "group", "category", "groupTooltip", "categoryTooltip", "disabledTooltip"]);
}
/** Replaces each string field that names a string-table key with its translation. */
function localizeFields<Record extends object>(record: Record, table: StringMap, fields: readonly string[]): Record {
    const next = { ...record } as { [key: string]: unknown };
    for (const field of fields) {
        const value = next[field];
        if (typeof value === "string") {
            next[field] = localizedText(value, table);
        }
    }
    return next as Record;
}
function localizedText(value: string, table: StringMap): string {
    return table[value] ?? value;
}
function recordValue(value: unknown): { [key: string]: unknown } | undefined {
    return value != null && typeof value === "object" && !Array.isArray(value) ? value as { [key: string]: unknown } : undefined;
}
function mapValues(values: { [key: string]: unknown }, transform: (value: unknown) => string): StringMap {
    return Object.fromEntries(Object.entries(values).map(([key, value]) => [key, transform(value)]));
}
function layoutDirection(value: unknown) {
    const normalized = String(value ?? "").trim().toLowerCase();
    return ["rtl", "right-to-left", "righttoleft"].includes(normalized) ? "rtl" : "ltr";
}
function findUnescapedEquals(line: string) {
    let quoted = false;
    let escaped = false;
    for (let i = 0; i < line.length; i += 1) {
        const char = line[i];
        if (escaped) {
            escaped = false;
        }
        else if (char === "\\") {
            escaped = true;
        }
        else if (char === '"') {
            quoted = !quoted;
        }
        else if (char === "=" && !quoted) {
            return i;
        }
    }
    return -1;
}
function findClosingQuote(value: string) {
    let escaped = false;
    for (let i = 1; i < value.length; i += 1) {
        const char = value[i];
        if (escaped) {
            escaped = false;
        }
        else if (char === "\\") {
            escaped = true;
        }
        else if (char === '"') {
            return i;
        }
    }
    return -1;
}
function unquoteKey(key: string) {
    return key.startsWith('"') && key.endsWith('"') ? unescapeTomlString(key.slice(1, -1)) : key;
}
function unescapeTomlString(value: string) {
    return value.replace(/\\([nrt"\\])/g, (_, escaped: string) => {
        switch (escaped) {
            case "n":
                return "\n";
            case "r":
                return "\r";
            case "t":
                return "\t";
            case '"':
                return '"';
            case "\\":
                return "\\";
            default:
                return escaped;
        }
    });
}
