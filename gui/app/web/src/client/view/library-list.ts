import { conditionMatches, hydrateRows, rowContext, rowMatchesFilter, splitPathList } from "../../../../shared/rendering.js";
import type { BundleManifest, CommandContext, ControlSpec, LibraryGroupBySpec, LibraryTabSpec, ManifestLocation, RowColumnSpec, RowSpec } from "../../../../shared/types.js";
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

const FALLBACK_LABELS: Readonly<Record<string, string>> = {
    "tabs.mygenomes.files.lab": "Lab Originals",
    "tabs.mygenomes.files.generated": "Generated",
    "tabs.mygenomes.files.all": "All Files",
    "groups.mygenomes.files.alignment": "Alignments (BAM/CRAM)",
    "groups.mygenomes.files.fastq": "Raw Reads (FASTQ)",
    "groups.mygenomes.files.vcf": "Variants (VCF)",
    "groups.mygenomes.files.microarray": "Microarray (RAW)",
    "groups.mygenomes.files.fasta": "Consensus (FASTA)",
    "groups.mygenomes.files.other": "Reports & Other",
};

function displayLabel(value: string): string {
    return FALLBACK_LABELS[value] ?? value;
}

export function parseSizeBytes(raw: unknown): number {
    if (typeof raw === "number" && Number.isFinite(raw)) return raw;
    const text = String(raw ?? "").trim();
    if (!text) return 0;
    const numeric = Number(text);
    if (Number.isFinite(numeric)) return numeric;
    const match = text.match(/^([\d.,]+)\s*(B|KB|MB|GB|TB)$/i);
    if (!match?.[1] || !match[2]) return 0;
    const amount = Number(match[1].replaceAll(",", ""));
    if (!Number.isFinite(amount)) return 0;
    const mult: Record<string, number> = { B: 1, KB: 1e3, MB: 1e6, GB: 1e9, TB: 1e12 };
    return amount * (mult[match[2].toUpperCase()] ?? 1);
}

export function formatGroupBytes(bytes: number): string {
    let value = Number(bytes) || 0;
    for (const unit of ["B", "KB", "MB", "GB"]) {
        if (value < 1000) {
            return unit === "B" ? `${value.toFixed(0)} ${unit}` : `${value.toFixed(1)} ${unit}`;
        }
        value /= 1000;
    }
    return `${value.toFixed(1)} TB`;
}

export function activeLibraryTab(control: ControlSpec, context: CommandContext, selectedTabId?: string): LibraryTabSpec | undefined {
    const tabs = control.tabs;
    if (!tabs?.length) return undefined;
    if (!(control.tabsVisibleWhen ?? []).every((condition) => conditionMatches(condition, context))) return undefined;
    return tabs.find((tab) => tab.id === selectedTabId) ?? tabs[0];
}

export function filterRowsByTab(rows: RowSpec[], tab?: LibraryTabSpec): RowSpec[] {
    if (!tab?.tag) return rows;
    return rows.filter((row) => (row.tags ?? []).some((tag) => String(tag.id ?? "") === tab.tag));
}

export function groupLibraryRows(rows: RowSpec[], groupBy?: LibraryGroupBySpec): Array<{ key: string; rows: RowSpec[]; collapsed: boolean }> {
    if (!groupBy) {
        return rows.map((row) => ({ key: "", rows: [row], collapsed: false }));
    }
    const minCount = groupBy.minCount ?? 3;
    const buckets = new Map<string, RowSpec[]>();
    for (const row of rows) {
        const value = String(row.values?.[groupBy.value] ?? "");
        const list = buckets.get(value) ?? [];
        list.push(row);
        buckets.set(value, list);
    }
    return [...buckets.entries()].map(([groupValue, items]) => ({
        key: groupValue,
        rows: items,
        collapsed: items.length >= minCount,
    }));
}

export function renderLibraryList(control: ControlSpec, context: CommandContext, location: ManifestLocation, invocations: ActionInvocations = new Map(), headerActions = "") {
    const listed = withoutRemovedRows(control, modeRows(control, state.manifest, state.uiMode));
    const key = `control:${control.id}`;
    const activeTab = activeLibraryTab(control, context, state.libraryTabs.get(key));
    const tabRows = filterRowsByTab(listed, activeTab);
    const hide = control.hideRows as { label?: unknown; tooltip?: unknown; advancedOnly?: boolean } | undefined;
    const showHide = Boolean(!activeTab && listed.length && hide && typeof hide.label === "string" && isShownInUIMode(hide, state.uiMode));
    const hiddenTags = showHide ? hiddenRowTags(control, state.libraryHideRows.get(key)) : [];
    const columns = (control.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const sort = state.librarySorts.get(key);
    const rows = sortedRows(tabRows.filter((row) => !(row.tags ?? []).some((tag) => hiddenTags.includes(String(tag.id ?? "")))), columns, sort);
    if (state.loadingDataSources.has(key) && !state.dataSourcePayloads.has(key)) {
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
    const selectable = control.selectable;
    const checked = new Set(selectable ? splitPathList(state.fieldValues[selectable.field]) : []);
    const rowValue = (row: RowSpec) => selectable ? String(row.values?.[selectable.value] ?? "") : "";
    const checkCell = (row: RowSpec) => `<td class="row-check"><input type="checkbox" data-library-select="${escapeAttribute(selectable?.field ?? "")}"
        value="${escapeAttribute(rowValue(row))}" aria-label="${escapeAttribute(row.title ?? row.id)}" ${checked.has(rowValue(row)) ? "checked" : ""}></td>`;
    const visibleChecked = rows.filter((row) => checked.has(rowValue(row))).length;
    const rowActions = control.rowActions ?? [];
    const leadingActions = rowActions.filter((action) => action.placement === "leading");
    const trailingActions = rowActions.filter((action) => action.placement !== "leading");
    const actionCell = (actions: typeof rowActions, contextForRow: CommandContext, className: string) =>
        `<td class="${className}"><div class="row-actions">${renderActions(actions.map((action) => actionTitledForUIMode(action, state.uiMode)), contextForRow, location, true, invocations, undefined, false, true)}</div></td>`;
    const filter = state.libraryFilters.get(key) ?? "";
    const matches = rows.filter((row) => rowMatchesFilter(rowFilterText(row, columns), filter)).length;
    const suppressTag = activeTab?.tag;
    const renderDataRow = (row: RowSpec, extraClass = "") => {
        const contextForRow = rowContext(context, row);
        const filterText = rowFilterText(row, columns);
        return `<tr class="${extraClass}" data-filter-text="${escapeAttribute(filterText)}" ${rowMatchesFilter(filterText, filter) ? "" : "hidden"}>
                      ${selectable ? checkCell(row) : ""}
                      ${leadingActions.length ? actionCell(leadingActions, contextForRow, "row-actions-leading") : ""}
                      ${columns.map((column) => `<td>${renderRowCell(row, column, suppressTag)}</td>`).join("")}
                      ${trailingActions.length ? actionCell(trailingActions, contextForRow, "") : ""}
                    </tr>`;
    };
    const tabsHtml = activeTab && control.tabs?.length
        ? `<div class="library-tabs" role="tablist" aria-label="${escapeAttribute(control.label)}">
            ${control.tabs.map((tab) => {
                const count = filterRowsByTab(listed, tab).length;
                const selected = tab.id === activeTab.id;
                return `<button type="button" role="tab" class="library-tab${selected ? " active" : ""}" aria-selected="${selected}" data-library-tab="${escapeAttribute(key)}" data-library-tab-id="${escapeAttribute(tab.id)}">${escapeHTML(displayLabel(tab.label))} <span class="library-tab-count">${count}</span></button>`;
            }).join("")}
          </div>`
        : "";
    const colSpanBeforeSize = Math.max(1, columns.length + (leadingActions.length ? 1 : 0) - 1);
    const bodyHtml = control.groupBy && !filter.trim()
        ? groupLibraryRows(rows, control.groupBy).map(({ key: groupValue, rows: groupItems, collapsed }) => {
            if (!collapsed) {
                return groupItems.map((row) => renderDataRow(row)).join("");
            }
            const expandKey = `${key}:${activeTab?.id ?? "all"}:${groupValue}`;
            const expanded = state.libraryExpandedGroups.has(expandKey);
            const label = displayLabel(control.groupBy?.labels?.[groupValue] ?? (groupValue || "Other"));
            const groupValues = selectable ? groupItems.map(rowValue).filter(Boolean) : [];
            const allGroupChecked = groupValues.length > 0 && groupValues.every((v) => checked.has(v));
            const sizeField = control.groupBy?.sizeValue;
            const totalBytes = groupItems.reduce((sum, item) => {
                const fromField = sizeField ? parseSizeBytes(item.values?.[sizeField]) : 0;
                return sum + (fromField || parseSizeBytes(item.values?.size));
            }, 0);
            const totalSize = totalBytes > 0 ? formatGroupBytes(totalBytes) : "";
            const groupHeader = `<tr class="library-group-row" data-library-group-toggle="${escapeAttribute(expandKey)}" aria-expanded="${expanded}">
                ${selectable ? `<td class="row-check"><input type="checkbox" data-library-select-group="${escapeAttribute(selectable.field)}" data-group-values="${escapeAttribute(groupValues.join("\n"))}" aria-label="${escapeAttribute(label)}" ${allGroupChecked ? "checked" : ""}></td>` : ""}
                <td colspan="${colSpanBeforeSize}" class="library-group-cell">
                  <button type="button" class="library-group-button" data-library-group-toggle="${escapeAttribute(expandKey)}" aria-expanded="${expanded}">
                    <span class="library-group-chevron" aria-hidden="true">${expanded ? "▾" : "▸"}</span>
                    <span class="library-group-label">${escapeHTML(label)}</span>
                    <span class="pill secondary">${groupItems.length}</span>
                  </button>
                </td>
                <td class="library-group-size">${escapeHTML(totalSize)}</td>
                ${trailingActions.length ? "<td></td>" : ""}
              </tr>`;
            return expanded
                ? groupHeader + groupItems.map((row) => renderDataRow(row, "library-group-member")).join("")
                : groupHeader;
        }).join("")
        : rows.map((row) => renderDataRow(row)).join("");
    return `
    <div class="library-list">
      ${renderLibraryFacts(control.facts)}
      ${tabsHtml}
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
      ${listed.length
        ? `<p class="empty" role="status" data-library-no-matches="${escapeAttribute(key)}" ${matches || !rows.length ? "hidden" : ""}>${escapeHTML(state.labels.libraryNoMatchesTitle)}</p>`
        : ""}
      ${rows.length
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
                ${bodyHtml}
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

export function renderRowCell(row: RowSpec, column: RowColumnSpec, suppressTag?: string) {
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
            ...(row.tags ?? [])
                .filter((tag) => !suppressTag || String(tag.id ?? "") !== suppressTag)
                .map((tag) => `<span class="pill ${escapeAttribute(tag.style ?? "secondary")}">${escapeHTML(localizedTag(tag))}</span>`),
        ].join("")
        : "";
    const tooltip = column.id === "name" ? row.tooltip?.trim() : valueTooltip;
    const label = tooltip
        ? `<span class="row-name-tooltip" tabindex="0" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(value)}</span>`
        : escapeHTML(value);
    const detail = typeof column.detail === "string" ? String(row.values?.[column.detail] ?? "").trim() : "";
    return `<div>${label}${detail ? `<div class="cell-detail">${escapeHTML(detail)}</div>` : ""}${tags ? `<div class="pill-row">${tags}</div>` : ""}</div>`;
}
