import { hydrateRows, rowContext, rowMatchesFilter, splitPathList } from "../../../../shared/rendering.js";
import type { BundleManifest, CommandContext, ControlSpec, ManifestLocation, RowColumnSpec, RowSpec } from "../../../../shared/types.js";
import { actionTitledForUIMode, basicCommandPrefixes, commandRunBy, isShownInUIMode, visibleRows, type UIMode } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { buildTagStyle, localizedStatus, localizedTag, renderLoadingBox, renderLoadingInline, renderTooltip, tagStyle } from "../model.js";
import { state } from "../state.js";
import { renderActions } from "./actions.js";
import { renderDefaultSortButton, renderSortableHeading, sortedRows } from "./library-sort.js";

/** A list's rows for this mode: Basic leaves out rows only Advanced's commands use (`rowCommandsValue`). */
export function modeRows(control: ControlSpec, manifest: BundleManifest | null, mode: UIMode): RowSpec[] {
    const rows = visibleRows(hydrateRows(control), mode);
    const value = typeof control.rowCommandsValue === "string" ? control.rowCommandsValue : "";
    if (mode !== "basic" || !value || !manifest) {
        return rows;
    }
    const prefixes = basicCommandPrefixes(manifest, control);
    return rows.filter((row) => {
        const commands = String(row.values?.[value] ?? "").split(",").map((command) => command.trim()).filter(Boolean);
        return !commands.length || commands.some((command) => commandRunBy(command, prefixes));
    });
}

/** A list's rows less those its `selectable.removedField` lists (proposals the user removed from the list). */
export function withoutRemovedRows<T extends { values?: Record<string, unknown> }>(control: ControlSpec, rows: T[]): T[] {
    const selectable = control.selectable;
    const removed = new Set(selectable?.removedField ? splitPathList(state.fieldValues[selectable.removedField]) : []);
    return removed.size && selectable ? rows.filter((row) => !removed.has(String(row.values?.[selectable.value] ?? ""))) : rows;
}

/** The tag ids the list's "hide" checkbox covers, when it's checked (as it is until the user unchecks it). */
export function hiddenRowTags(control: ControlSpec, checked: boolean | undefined): string[] {
    const hide = control.hideRows as { tags?: unknown; checked?: unknown } | undefined;
    if (!hide || !Array.isArray(hide.tags) || !(checked ?? hide.checked !== false)) {
        return [];
    }
    return hide.tags.map(String);
}

export function renderLibraryList(control: ControlSpec, context: CommandContext, location: ManifestLocation, invocations: ActionInvocations = new Map(), headerActions = "", preview = false) {
    const listed = withoutRemovedRows(control, modeRows(control, state.manifest, state.uiMode));
    const key = `control:${control.id}`;
    const hide = control.hideRows as { label?: unknown; tooltip?: unknown; advancedOnly?: boolean } | undefined;
    const showHide = Boolean(listed.length && hide && typeof hide.label === "string" && isShownInUIMode(hide, state.uiMode));
    const hiddenTags = showHide ? hiddenRowTags(control, state.libraryHideRows.get(key)) : [];
    const columns = (control.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const sort = state.librarySorts.get(key);
    const rows = sortedRows(listed.filter((row) => !(row.tags ?? []).some((tag) => hiddenTags.includes(String(tag.id ?? "")))), columns, sort);
    if (!preview && state.loadingDataSources.has(key) && !state.dataSourcePayloads.has(key)) {
        return `
      <div class="library-list">
        <div class="library-list-header">
          <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
          ${headerActions ? `<div class="row-actions">${headerActions}</div>` : ""}
        </div>
        ${renderLoadingBox(state.labels.loadingTitle)}
      </div>
    `;
    }
    const selectable = preview ? undefined : control.selectable;
    const checked = new Set(selectable ? splitPathList(state.fieldValues[selectable.field]) : []);
    const rowValue = (row: RowSpec) => selectable ? String(row.values?.[selectable.value] ?? "") : "";
    const checkCell = (row: RowSpec) => `<td class="row-check"><input type="checkbox" data-library-select="${escapeAttribute(selectable?.field ?? "")}"
        value="${escapeAttribute(rowValue(row))}" aria-label="${escapeAttribute(row.title ?? row.id)}" ${checked.has(rowValue(row)) ? "checked" : ""}></td>`;
    const visibleChecked = rows.filter((row) => checked.has(rowValue(row))).length;
    const rowActions = control.rowActions ?? [];
    const leadingActions = rowActions.filter((action) => action.placement === "leading");
    const trailingActions = rowActions.filter((action) => action.placement !== "leading");
    const actionCell = (actions: typeof rowActions, contextForRow: CommandContext | undefined, className: string) =>
        `<td class="${className}">${contextForRow ? `<div class="row-actions">${renderActions(actions.map((action) => actionTitledForUIMode(action, state.uiMode)), contextForRow, location, true, invocations, undefined, false, true)}</div>` : ""}</td>`;
    const filter = state.libraryFilters.get(key) ?? "";
    const matches = rows.filter((row) => rowMatchesFilter(rowFilterText(row, columns), filter)).length;
    return `
    <div class="library-list">
      ${renderLibraryFacts(control.facts)}
      <div class="library-list-header">
        <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
        ${listed.length
        ? `<input type="search" class="library-filter" data-library-filter="${escapeAttribute(key)}"
              value="${escapeAttribute(filter)}" placeholder="${escapeAttribute(state.labels.libraryFilterLabel)}"
              aria-label="${escapeAttribute(state.labels.libraryFilterLabel)}">
          ${renderDefaultSortButton(key, sort)}`
        : ""}
        ${showHide
        ? `<label class="library-hide-rows"><input type="checkbox" data-library-hide-rows="${escapeAttribute(key)}" ${hiddenTags.length ? "checked" : ""}> ${escapeHTML(String(hide?.label ?? ""))}${typeof hide?.tooltip === "string" ? renderTooltip(hide.tooltip) : ""}</label>`
        : ""}
        ${headerActions ? `<div class="row-actions">${headerActions}</div>` : ""}
      </div>
      ${preview ? renderLoadingInline(state.labels.loadingTitle) : ""}
      ${listed.length
        ? `<p class="empty" role="status" data-library-no-matches="${escapeAttribute(key)}" ${matches ? "hidden" : ""}>${escapeHTML(state.labels.libraryNoMatchesTitle)}</p>`
        : ""}
      ${listed.length
        ? `<div class="table-wrap" data-scroll-key="${escapeAttribute(key)}" tabindex="0" role="region" aria-label="${escapeAttribute(control.label)}"><table>
              <thead><tr>
                ${selectable ? `<th class="row-check"><input type="checkbox" data-library-select-all="${escapeAttribute(selectable.field)}"
                    aria-label="${escapeAttribute(state.labels.librarySelectAllLabel ?? "")}" title="${escapeAttribute(state.labels.librarySelectAllLabel ?? "")}"
                    ${rows.length && visibleChecked === rows.length ? "checked" : ""}></th>` : ""}
                ${leadingActions.length ? `<th class="row-actions-leading"><span class="visually-hidden">${escapeHTML(state.labels.actionsColumnTitle)}</span></th>` : ""}
                ${columns.map((column) => renderSortableHeading(key, column, sort)).join("")}
                ${trailingActions.length ? `<th>${escapeHTML(state.labels.actionsColumnTitle)}</th>` : ""}
              </tr></thead>
              <tbody>
                ${rows
            .map((row) => {
            const contextForRow = preview ? undefined : rowContext(context, row);
            const filterText = rowFilterText(row, columns);
            return `<tr data-filter-text="${escapeAttribute(filterText)}" ${rowMatchesFilter(filterText, filter) ? "" : "hidden"}>
                      ${selectable ? checkCell(row) : ""}
                      ${leadingActions.length ? actionCell(leadingActions, contextForRow, "row-actions-leading") : ""}
                      ${columns.map((column) => `<td>${renderRowCell(row, column)}</td>`).join("")}
                      ${trailingActions.length ? actionCell(trailingActions, contextForRow, "") : ""}
                    </tr>`;
        })
            .join("")}
              </tbody>
            </table></div>`
        : !control.dataSource || state.dataSourcePayloads.has(key)
            ? `<p class="empty">${escapeHTML(state.labels.libraryEmptyTitle)}</p>`
            : ""}
    </div>
  `;
}
/** Facts a list's data source reports about where it ran (the Tools page: the computer), as a label/value list. */
export function renderLibraryFacts(facts: unknown): string {
    const rows = (Array.isArray(facts) ? facts : [])
        .map((fact) => fact as { label?: unknown; value?: unknown })
        .filter((fact) => typeof fact.label === "string" && typeof fact.value === "string" && fact.value);
    if (!rows.length) {
        return "";
    }
    return `<dl class="library-facts">${rows.map((fact) => `<div><dt>${escapeHTML(String(fact.label))}</dt><dd>${escapeHTML(String(fact.value))}</dd></div>`).join("")}</dl>`;
}
/** What a table's keyword filter searches: the row's title, tags, status and shown cells, lower case. */
export function rowFilterText(row: RowSpec, columns: RowColumnSpec[]): string {
    return [
        row.title,
        ...(row.tags ?? []).map((tag) => localizedTag(tag)),
        localizedStatus(row.status),
        ...columns.map((column) => column.id === "status" || column.id === "name" ? "" : row.values?.[column.id]),
        ...columns.map((column) => typeof column.detail === "string" ? row.values?.[column.detail] : ""),
        ...columns.map((column) => typeof column.valueTooltip === "string" ? row.values?.[column.valueTooltip] : ""),
    ].map((part) => String(part ?? "")).join(" ").toLowerCase();
}

export function renderRowCell(row: RowSpec, column: RowColumnSpec) {
    const value = column.id === "name" ? row.title ?? row.values?.[column.id] ?? row.id : column.id === "status" ? localizedStatus(row.status ?? row.values?.status ?? "") : row.values?.[column.id] ?? "";
    const valueTooltip = typeof column.valueTooltip === "string" ? String(row.values?.[column.valueTooltip] ?? "").trim() : "";
    const hover = valueTooltip ? ` tabindex="0" data-tooltip="${escapeAttribute(valueTooltip)}"` : "";
    if (column.id === "build" || column.id === "tag") {
        const style = buildTagStyle(value);
        return style ? `<div><span class="pill build ${style}"${hover}>${escapeHTML(value)}</span></div>` : "<div></div>";
    }
    const tags = column.id === "name"
        ? [
            row.status ? `<span class="pill ${tagStyle(row.status)}">${escapeHTML(localizedStatus(row.status))}</span>` : "",
            ...(row.tags ?? []).map((tag) => `<span class="pill ${escapeAttribute(tag.style ?? "secondary")}">${escapeHTML(localizedTag(tag))}</span>`),
        ].join("")
        : "";
    const tooltip = column.id === "name" ? row.tooltip?.trim() : valueTooltip;
    const label = tooltip
        ? `<span class="row-name-tooltip" tabindex="0" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(value)}</span>`
        : escapeHTML(value);
    const detail = typeof column.detail === "string" ? String(row.values?.[column.detail] ?? "").trim() : "";
    return `<div>${label}${detail ? `<div class="cell-detail">${escapeHTML(detail)}</div>` : ""}${tags ? `<div class="pill-row">${tags}</div>` : ""}</div>`;
}
