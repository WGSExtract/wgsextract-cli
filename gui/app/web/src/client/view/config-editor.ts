import { configValueKey, formatStorageBytes } from "../../../../shared/rendering.js";
import type { ConfigSetting, ControlSpec, ManifestLocation } from "../../../../shared/types.js";
import { displayWorkspacePath, resolveWorkspaceDisplayPath, type WorkspaceRoots } from "../../../../shared/workspace-paths.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { configDataSourceContext, displayOption, renderTooltip, workspaceRoots } from "../model.js";
import { ensureDataSource } from "../operations.js";
import { state } from "../state.js";
import { renderDataSourceError, type ReportSetupRequired } from "./data-source-error.js";
import { pathInputAttributes } from "./path-input.js";
import { renderStorageAdvisory } from "./storage-advisory.js";

function effectiveDefaultValue(setting: ConfigSetting, roots?: WorkspaceRoots): string | undefined {
    if (typeof setting.defaultValue !== "string") {
        return undefined;
    }
    if (
        setting.key === "reference_genome_library" &&
        setting.defaultValue === "{{usersWorkspace}}/genomes"
    ) {
        const cfg = state.configValues ?? {};
        const myGenomesRaw =
            cfg["wgs_settings.mygenomes_library"] ??
            cfg.mygenomes_library ??
            Object.entries(cfg).find(([k]) => k.endsWith(".mygenomes_library"))?.[1] ??
            "";
        const myGenomes = String(myGenomesRaw).trim();
        const normMyGenomes = roots ? displayWorkspacePath(myGenomes, roots) : myGenomes;
        if (normMyGenomes === "{{usersWorkspace}}/genomes") {
            return "{{usersWorkspace}}/reference-genomes";
        }
    }
    return setting.defaultValue;
}

export function configSettingDefaultDisplay(setting: ConfigSetting): string {
    const def = effectiveDefaultValue(setting, workspaceRoots());
    if (typeof def !== "string") {
        return "";
    }
    return def || setting.placeholder || "";
}

export function isConfigSettingAtDefault(setting: ConfigSetting, rawValue: unknown, roots: WorkspaceRoots): boolean {
    const def = effectiveDefaultValue(setting, roots);
    if (typeof def !== "string") {
        return true;
    }
    const trimmed = String(rawValue ?? "").trim();
    if (!trimmed) {
        return true;
    }
    if (!def) {
        return setting.placeholder ? trimmed === setting.placeholder.trim() : false;
    }
    return displayWorkspacePath(trimmed, roots) === displayWorkspacePath(def, roots);
}

export function configSettingRestoreDefaultValue(setting: ConfigSetting, roots: WorkspaceRoots): string {
    const def = effectiveDefaultValue(setting, roots);
    if (typeof def !== "string" || !def) {
        return "";
    }
    return resolveWorkspaceDisplayPath(def, roots);
}

export function normalizeConfigSettingInput(setting: ConfigSetting, input: string): string {
    if (setting.defaultValue === "" && setting.placeholder && input.trim() === setting.placeholder.trim()) {
        return "";
    }
    return input;
}

export function renderConfigEditor(control: ControlSpec, location: ManifestLocation, reportSetupRequired?: ReportSetupRequired) {
    return `
    <div class="config-editor">
      ${control.configFile
        ? `<label class="form-row">
              <span class="row-label">${escapeHTML(control.label || state.labels.settingsFileLabel)}${renderTooltip(control.tooltip)}</span>
              <span class="input-button-row">
                <input type="text" ${pathInputAttributes(state.configFilePaths[control.id] ?? control.configFile.path, "mono")}
                  data-config-path="${escapeAttribute(control.id)}">
                <button type="button" class="secondary-button" data-load-config="${escapeAttribute(control.id)}">${escapeHTML(state.labels.loadButtonTitle)}</button>
              </span>
            </label>
            <button type="button" class="visually-hidden" data-save-config="${escapeAttribute(control.id)}">${escapeHTML(state.labels.saveButtonTitle)}</button>`
        : `<div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>`}
      ${(control.settings ?? []).filter((setting) => state.uiMode === "advanced" || setting.advancedOnly !== true).map((setting) => {
          const field = renderConfigSetting(control, setting, location);
          return field + (setting.dataSource ? renderDataSourceError(`setting:${control.id}.${setting.id}`, reportSetupRequired) : "");
      }).join("")}
    </div>
  `;
}
export function renderConfigSetting(control: ControlSpec, setting: ConfigSetting, controlLocation: ManifestLocation) {
    const key = `${control.id}.${setting.id}`;
    let options = setting.options ?? [];
    if (setting.dataSource) {
        const context = configDataSourceContext(control);
        ensureDataSource(`setting:${key}`, { ...controlLocation, settingID: setting.id }, context);
        options = state.dataSourcePayloads.get(`setting:${key}`)?.options ?? options;
    }
    const value = state.configValues[configValueKey(control, setting)] ?? setting.value ?? "";
    const common = `data-config-control="${escapeAttribute(control.id)}" data-config-setting="${escapeAttribute(setting.id)}"`;
    if (setting.kind === "dropdown") {
        return `
      <label class="form-row">
        <span class="row-label">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</span>
        <select ${common}>
          ${options
            .map((option) => `<option value="${escapeAttribute(option.id)}" ${option.id === String(value) ? "selected" : ""}>${escapeHTML(displayOption(option))}</option>`)
            .join("")}
        </select>
      </label>
    `;
    }
    if (setting.kind === "toggle") {
        return `
      <label class="toggle-row">
        <span class="row-label">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</span>
        <input type="checkbox" ${value === true || value === "true" ? "checked" : ""} ${common} data-toggle>
      </label>
    `;
    }
    const inputID = `setting-${control.id}-${setting.id}`;
    const advisoryID = `${inputID}-storage-advisory`;
    const advisory = setting.kind === "path" ? renderStorageAdvisory(setting.key ?? setting.id, value, advisoryID) : "";
    const folderKey = setting.key ?? setting.id;
    const isMovableFolder = setting.kind === "path" && setting.moveContents === true;
    const folderUsage = isMovableFolder ? state.storageSummary?.folders?.[folderKey] : undefined;
    const sizeBadge = isMovableFolder
        ? `<span class="storage-size-badge" data-folder-storage-size="${escapeAttribute(folderKey)}"${folderUsage ? ` data-tooltip="${escapeAttribute(folderUsage.path)}"` : " hidden"}>${folderUsage ? escapeHTML(formatStorageBytes(folderUsage.bytes)) : ""}</span>`
        : "";
    const hasDefault = setting.kind === "path" && typeof setting.defaultValue === "string";
    const roots = hasDefault ? workspaceRoots() : undefined;
    const isDefault = hasDefault && roots ? isConfigSettingAtDefault(setting, value, roots) : true;
    const displayedPath = hasDefault && !String(value ?? "").trim()
        ? configSettingDefaultDisplay(setting)
        : value;
    const defaultButton = hasDefault
        ? `<button type="button" class="secondary-button" data-config-path-default="${escapeAttribute(control.id)}:${escapeAttribute(setting.id)}"${isDefault ? " disabled" : ""}>${escapeHTML(state.labels.workspaceLocationUseDefaultTitle ?? "Use Default")}</button>`
        : "";
    return `
    <div class="form-row">
      <label class="row-label" for="${escapeAttribute(inputID)}">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</label>
      ${setting.kind === "path"
        ? `<div><span class="input-button-row config-path-row"><input id="${escapeAttribute(inputID)}" type="text" ${pathInputAttributes(displayedPath)} placeholder="${escapeAttribute(setting.placeholder ?? "")}" ${common}${advisory ? ` aria-describedby="${escapeAttribute(advisoryID)}"` : ""}>
              <button type="button" class="secondary-button" data-config-path-prompt="${escapeAttribute(control.id)}:${escapeAttribute(setting.id)}">${escapeHTML(state.labels.chooseButtonTitle)}</button>${defaultButton}${sizeBadge}</span>${advisory}</div>`
        : `<input id="${escapeAttribute(inputID)}" type="text" value="${escapeAttribute(value)}" placeholder="${escapeAttribute(setting.placeholder ?? "")}" ${common}>`}
    </div>
  `;
}
