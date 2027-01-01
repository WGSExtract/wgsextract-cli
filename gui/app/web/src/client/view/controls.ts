import { applyDataSourcePayload, conditionMatches, firstPathValue, optionDisabledReason, splitPathList } from "../../../../shared/rendering.js";
import type { CommandContext, ControlSpec, ManifestLocation } from "../../../../shared/types.js";
import { visibleOptions } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { commandContext, displayOption, renderInlineError, renderLoadingInline, renderTooltip } from "../model.js";
import { desktopText } from "../desktop-text.js";
import { ensureDataSource } from "../operations.js";
import { state } from "../state.js";
import { renderCheckboxGroup } from "./checkbox-group.js";
import { matrixClaims, renderCheckboxMatrix } from "./checkbox-matrix.js";
import { renderConfigEditor } from "./config-editor.js";
import { renderDataSourceError, type ReportSetupRequired } from "./data-source-error.js";
import { renderLibraryList } from "./library-list.js";
import { pathInputAttributes } from "./path-input.js";

/** Consecutive `"layout": "inline"` controls share one row, side by side. */
export function renderControls(
    controls: ControlSpec[],
    context: CommandContext,
    location: ManifestLocation,
    invocations: ActionInvocations,
    reportSetupRequired?: ReportSetupRequired,
    trailingInlineHtml = "",
    afterControlHtml: ReadonlyMap<string, string> = new Map(),
    headerActionsHtml: ReadonlyMap<string, string> = new Map(),
): string {
    const isInline = (control: ControlSpec) =>
        control.layout === "inline" && (control.kind === "checkboxGroup" || control.kind === "text");
    // A checkbox matrix shows its row groups itself.
    const claimed = matrixClaims(controls).rows;
    let html = "";
    let row: string[] = [];
    let rowKind: string | null = null;
    const flush = () => {
        if (row.length) {
            html += `<div class="control-row">${row.join("")}</div>`;
            row = [];
        }
        rowKind = null;
    };
    for (const control of controls) {
        if (claimed.has(control.id) || control.kind === "hidden") {
            continue;
        }
        if (isInline(control)) {
            if (rowKind !== null && rowKind !== control.kind) {
                flush();
            }
            rowKind = control.kind;
            row.push(renderControl(control, context, location, invocations, controls, reportSetupRequired));
            const actions = afterControlHtml.get(control.id);
            if (actions) {
                flush();
                html += actions;
            }
            continue;
        }
        flush();
        html += renderControl(control, context, location, invocations, controls, reportSetupRequired, headerActionsHtml.get(control.id) ?? "");
        html += afterControlHtml.get(control.id) ?? "";
    }
    if (trailingInlineHtml) {
        row.push(trailingInlineHtml);
    }
    flush();
    return html;
}
export function renderControl(control: ControlSpec, sectionContext: CommandContext, sectionLocation: ManifestLocation, invocations: ActionInvocations = new Map(), shownControls: readonly ControlSpec[] = [], reportSetupRequired?: ReportSetupRequired, headerActions = "") {
    const key = `control:${control.id}`;
    const location: ManifestLocation = { ...sectionLocation, controlID: control.id };
    let renderedControl = control;
    let preview = false;
    if (control.dataSource) {
        ensureDataSource(key, location, commandContext());
        const payload = state.dataSourcePayloads.get(key);
        if (payload) {
            renderedControl = applyDataSourcePayload(control, payload);
        } else if (control.kind === "libraryList" && state.loadingDataSources.has(key)) {
            const stale = state.staleDataSourcePayloads.get(key);
            if (stale?.rows) {
                renderedControl = { ...control, rows: stale.rows };
                preview = true;
            }
        }
    }
    const loading = state.loadingDataSources.has(key);
    let body = "";
    switch (renderedControl.kind) {
        case "heading":
            body = `<h4 class="control-group-heading">${escapeHTML(renderedControl.label)}</h4>`;
            break;
        case "text":
        case "path":
            body = renderTextControl(renderedControl);
            break;
        case "dropdown":
            body = renderDropdownControl(renderedControl, sectionContext);
            break;
        case "radio":
            body = renderRadioControl(renderedControl, sectionContext);
            break;
        case "toggle":
            body = renderToggleControl(renderedControl);
            break;
        case "checkboxGroup":
            body = renderCheckboxGroup(renderedControl, sectionContext);
            break;
        case "checkboxMatrix":
            body = renderCheckboxMatrix(renderedControl, shownControls, sectionContext, sectionLocation, invocations, state.dataSourcePayloads.get(key));
            break;
        case "infoGrid":
            body = renderInfoGrid(renderedControl);
            break;
        case "libraryList":
            body = renderLibraryList(renderedControl, sectionContext, location, invocations, headerActions, preview);
            break;
        case "configEditor":
            body = renderConfigEditor(renderedControl, location, reportSetupRequired);
            break;
        default:
            body = renderInlineError(`Unsupported control kind: ${renderedControl.kind}`);
    }
    return `
    <div class="control">
      ${body}
      ${loading && renderedControl.kind !== "libraryList" ? renderLoadingInline(state.labels.loadingTitle) : ""}
      ${control.dataSource ? renderDataSourceError(key, reportSetupRequired) : ""}
    </div>
  `;
}
export function renderTextControl(control: ControlSpec) {
    const inputID = `control-${control.id}`;
    const rawValue = state.fieldValues[control.id] ?? control.value ?? "";
    const isMultiPath = control.kind === "path" && control.multiple === true;
    const paths = isMultiPath ? splitPathList(rawValue) : [];
    const primaryValue = isMultiPath ? (paths[0] ?? "") : rawValue;
    const pathDisplay = control.pathDisplay === "absolute" ? {
        resolvedPath: state.dataSourcePayloads.get(`control:${control.pathDisplaySource}`)?.displayPaths?.[control.id],
    } : undefined;
    const valueAttributes = control.kind === "path" ? pathInputAttributes(primaryValue, "", pathDisplay) : `value="${escapeAttribute(rawValue)}"`;
    const input = `<input id="${escapeAttribute(inputID)}" type="text" ${valueAttributes}
        placeholder="${escapeAttribute(control.placeholder ?? "")}" data-field-id="${escapeAttribute(control.id)}">`;
    const showInlineViewer = state.manifest?.id === "wgs-extract"
        && control.id === "vcf_path"
        && state.activePageID !== "vcf"
        && state.activePageID !== "extract-vcf"
        && /\.(g\.?vcf|vcf)\.(gz|bgz)$/i.test(String(firstPathValue(rawValue)));
    const multiList = isMultiPath && paths.length > 1
        ? `<ol class="multi-path-list" data-multi-path-list="${escapeAttribute(control.id)}">${paths.map((entry, index) => {
            const name = entry.split(/[\\/]/).pop() ?? entry;
            const removeLabel = escapeAttribute(desktopText("desktop.removePath", { name }));
            return `<li class="multi-path-item" title="${escapeAttribute(entry)}"><span class="multi-path-index">${index + 1}.</span><span class="multi-path-name">${escapeHTML(name)}</span>${index === 0 ? `<span class="multi-path-badge">${escapeHTML(desktopText("desktop.primaryPath"))}</span>` : ""}<button type="button" class="multi-path-remove" data-path-remove="${escapeAttribute(control.id)}:${index}" aria-label="${removeLabel}" title="${removeLabel}">×</button></li>`;
        }).join("")}</ol>`
        : "";
    const isInlineText = control.kind === "text" && control.layout === "inline";
    return `
    <div class="form-row${multiList ? " form-row-stacked" : ""}${isInlineText ? " form-row-inline" : ""}">
      <label class="row-label" for="${escapeAttribute(inputID)}">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</label>
      ${control.kind === "path"
        ? `<div class="path-control-stack"><span class="input-button-row${isMultiPath ? " input-button-row-multi" : ""}">${input}<button type="button" class="secondary-button" data-path-prompt="${escapeAttribute(control.id)}">${escapeHTML(state.labels.chooseButtonTitle)}</button>${isMultiPath ? `<button type="button" class="secondary-button" data-path-add="${escapeAttribute(control.id)}" title="Add additional files">+</button>` : ""}${showInlineViewer ? `<button type="button" class="secondary-button" data-view-reads="${escapeAttribute(control.id)}">${escapeHTML(state.labels.viewerStrings?.viewReads ?? "")}</button>` : ""}</span>${multiList}</div>`
        : input}
    </div>
  `;
}
export function renderDropdownControl(control: ControlSpec, context: CommandContext = commandContext()) {
    // The section's context holds the choice its actions run with: a disabled choice is replaced there by an enabled one.
    const value = context.fieldValues?.[control.id] ?? state.fieldValues[control.id] ?? control.value ?? control.options?.find((option) => option.selected)?.id ?? "";
    const options = visibleOptions(control.options, state.uiMode);
    // A list with nothing in it (no reference genome installed yet) says what to do instead of showing a blank menu.
    const emptyText = options.length === 0 && typeof control.emptyText === "string" ? control.emptyText : "";
    return `
    <label class="form-row">
      <span class="row-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</span>
      <select data-field-id="${escapeAttribute(control.id)}">
        ${emptyText
        ? `<option value="" selected disabled>${escapeHTML(emptyText)}</option>`
        : options
            .map((option) => {
            // An option its section's values rule out (no liftOver chain for a build) is greyed out and says why on hover.
            const disabled = optionDisabledReason(option, context, state.labels.actionUnavailableTitle);
            return `<option value="${escapeAttribute(option.id)}" ${option.id === String(value) ? "selected" : ""}${disabled ? ` disabled title="${escapeAttribute(disabled)}"` : ""}>${escapeHTML(displayOption(option))}</option>`;
        })
            .join("")}
      </select>
    </label>
  `;
}
export function renderRadioControl(control: ControlSpec, context: CommandContext) {
    const options = visibleOptions(control.options, state.uiMode).filter((option) => (option.visibleWhen ?? []).every((condition) => conditionMatches(condition, context)));
    const fallback = control.value ?? options.find((option) => option.selected)?.id ?? options[0]?.id ?? "";
    const rawValue = String(context.fieldValues?.[control.id] ?? state.fieldValues[control.id] ?? fallback);
    const value = options.some((option) => option.id === rawValue) ? rawValue : String(fallback);
    if (control.layout === "tabs") {
        const activeOption = options.find((option) => option.id === value);
        const description = typeof activeOption?.description === "string" ? activeOption.description.trim() : "";
        const label = control.label
            ? `<span class="row-label section-tabs-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</span>`
            : "";
        return `
    <div class="section-tabs-control">
      <div class="section-tabs-row">
        ${label}
        <div class="page-tabs section-tabs" role="tablist" aria-label="${escapeAttribute(control.label)}">
          ${options
        .map((option) => {
        const disabled = optionDisabledReason(option, context, state.labels.actionUnavailableTitle);
        const active = option.id === value;
        const tip = disabled || (typeof option.tooltip === "string" ? option.tooltip : "");
        return `<button type="button" role="tab" class="page-tab${active ? " active" : ""}" aria-selected="${active}" data-radio-tab="${escapeAttribute(control.id)}" data-option-id="${escapeAttribute(option.id)}"${tip ? ` data-tooltip="${escapeAttribute(tip)}" title="${escapeAttribute(tip)}"` : ""}${disabled ? " disabled" : ""}>${escapeHTML(displayOption(option))}</button>`;
    })
        .join("")}
        </div>
      </div>
      ${description ? `<p class="section-tab-description">${escapeHTML(description)}</p>` : ""}
    </div>
  `;
    }
    return `
    <div class="checkbox-group checkbox-group-inline" role="radiogroup" aria-label="${escapeAttribute(control.label)}">
      <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
      <div class="checkbox-options">
        ${options
        .map((option) => {
        const disabled = optionDisabledReason(option, context, state.labels.actionUnavailableTitle);
        const checked = option.id === value;
        return `
          <label class="checkbox-option${disabled ? " is-disabled" : ""}"${disabled ? ` title="${escapeAttribute(disabled)}"` : ""}>
            <input type="radio" name="control-${escapeAttribute(control.id)}" value="${escapeAttribute(option.id)}" data-field-id="${escapeAttribute(control.id)}" data-option-id="${escapeAttribute(option.id)}"${checked ? " checked" : ""}${disabled ? " disabled" : ""}>
            <span>${escapeHTML(displayOption(option))}</span>
          </label>
        `;
    })
        .join("")}
      </div>
    </div>
  `;
}
export function renderToggleControl(control: ControlSpec) {
    const checked = (state.fieldValues[control.id] ?? control.value ?? "") === "true";
    return `
    <label class="toggle-row">
      <span class="row-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</span>
      <input type="checkbox" ${checked ? "checked" : ""} data-field-id="${escapeAttribute(control.id)}" data-toggle>
    </label>
  `;
}
export function renderInfoGrid(control: ControlSpec) {
    return `
    <div>
      <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
      <div class="info-grid">
        ${(control.options ?? []).map((option) => `<div>${escapeHTML(displayOption(option))}</div>`).join("")}
      </div>
    </div>
  `;
}
