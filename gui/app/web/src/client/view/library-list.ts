import { hydrateRows, rowContext, rowMatchesFilter } from "../../../../shared/rendering.js";
import type { BundleManifest, CommandContext, ControlSpec, ManifestLocation, RowColumnSpec, RowSpec } from "../../../../shared/types.js";
import { actionTitledForUIMode, basicCommandPrefixes, commandRunBy, isShownInUIMode, visibleRows, type UIMode } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { buildTagStyle, localizedStatus, localizedTag, renderLoadingBox, renderTooltip, tagStyle } from "../model.js";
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

/** The tag ids the list's "hide" checkbox covers, when it's checked (as it is until the user unchecks it). */
export function hiddenRowTags(control: ControlSpec, checked: boolean | undefined): string[] {
    const hide = control.hideRows as { tags?: unknown; checked?: unknown } | undefined;
    if (!hide || !Array.isArray(hide.tags) || !(checked ?? hide.checked !== false)) {
        return [];
    }
    return hide.tags.map(String);
}

export function renderLibraryList(control: ControlSpec, context: CommandContext, location: ManifestLocation, invocations: ActionInvocations = new Map()) {
    const listed = modeRows(control, state.manifest, state.uiMode);
    const key = `control:${control.id}`;
    const hiddenTags = hiddenRowTags(control, state.libraryHideRows.get(key));
    const hide = control.hideRows as { label?: unknown } | undefined;
    const columns = (control.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const sort = state.librarySorts.get(key);
    const rows = sortedRows(listed.filter((row) => !(row.tags ?? []).some((tag) => hiddenTags.includes(String(tag.id ?? "")))), columns, sort);
    if (state.loadingDataSources.has(key) && !state.dataSourcePayloads.has(key)) {
        return `
      <div class="library-list">
        <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
        ${renderLoadingBox(state.labels.loadingTitle)}
      </div>
    `;
    }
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
        ${listed.length && hide && typeof hide.label === "string"
        ? `<label class="library-hide-rows"><input type="checkbox" data-library-hide-rows="${escapeAttribute(key)}" ${hiddenTags.length ? "checked" : ""}> ${escapeHTML(hide.label)}</label>`
        : ""}
      </div>
      ${listed.length
        ? `<p class="empty" role="status" data-library-no-matches="${escapeAttribute(key)}" ${matches ? "hidden" : ""}>${escapeHTML(state.labels.libraryNoMatchesTitle)}</p>`
        : ""}
      ${listed.length
        ? `<div class="table-wrap" data-scroll-key="${escapeAttribute(key)}" tabindex="0" role="region" aria-label="${escapeAttribute(control.label)}"><table>
              <thead><tr>
                ${columns.map((column) => renderSortableHeading(key, column, sort)).join("")}
                ${(control.rowActions ?? []).length ? `<th>${escapeHTML(state.labels.actionsColumnTitle)}</th>` : ""}
              </tr></thead>
              <tbody>
                ${rows
            .map((row) => {
            const contextForRow = rowContext(context, row);
            const filterText = rowFilterText(row, columns);
            return `<tr data-filter-text="${escapeAttribute(filterText)}" ${rowMatchesFilter(filterText, filter) ? "" : "hidden"}>
                      ${columns.map((column) => `<td>${renderRowCell(row, column)}</td>`).join("")}
                      ${(control.rowActions ?? []).length
                ? `<td><div class="row-actions">${renderActions((control.rowActions ?? []).map((action) => actionTitledForUIMode(action, state.uiMode)), contextForRow, location, true, invocations, undefined, false, true)}</div></td>`
                : ""}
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
    ].map((part) => String(part ?? "")).join(" ").toLowerCase();
}

export function renderRowCell(row: RowSpec, column: RowColumnSpec) {
    const value = column.id === "name" ? row.title ?? row.values?.[column.id] ?? row.id : column.id === "status" ? localizedStatus(row.status ?? row.values?.status ?? "") : row.values?.[column.id] ?? "";
    if (column.id === "build" || column.id === "tag") {
        const style = buildTagStyle(value);
        return style ? `<div><span class="pill build ${style}">${escapeHTML(value)}</span></div>` : "<div></div>";
    }
    const tags = column.id === "name"
        ? [
            row.status ? `<span class="pill ${tagStyle(row.status)}">${escapeHTML(localizedStatus(row.status))}</span>` : "",
            ...(row.tags ?? []).map((tag) => `<span class="pill ${escapeAttribute(tag.style ?? "secondary")}">${escapeHTML(localizedTag(tag))}</span>`),
        ].join("")
        : "";
    const tooltip = column.id === "name" ? row.tooltip?.trim() : "";
    const label = tooltip
        ? `<span class="row-name-tooltip" tabindex="0" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(value)}</span>`
        : escapeHTML(value);
    return `<div>${label}${tags ? `<div class="pill-row">${tags}</div>` : ""}</div>`;
}
