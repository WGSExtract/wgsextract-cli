import { conditionMatches, hydrateRows, rowContext, rowMatchesFilter, splitPathList } from "../../../../shared/rendering.js";
import type { BundleManifest, CommandContext, ControlSpec, LibraryGroupBySpec, LibraryTabSpec, ManifestLocation, RowColumnSpec, RowSpec, ValueMap } from "../../../../shared/types.js";
import { actionTitledForUIMode, basicCommandPrefixes, commandRunBy, isShownInUIMode, visibleRows, type UIMode } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { renderStopJob, runningJobControls } from "../job-controls.js";
import { buildTagStyle, localizedStatus, localizedTag, renderLoadingBox, renderLoadingInline, renderTooltip, tagStyle } from "../model.js";
import { state } from "../state.js";
import { parseTransferProgress } from "../terminal-output.js";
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
    if (tab?.statuses?.length) {
        const allowed = new Set(tab.statuses);
        return rows.filter((row) => allowed.has(String(row.status ?? "")));
    }
    if (!tab?.tag) return rows;
    return rows.filter((row) => (row.tags ?? []).some((tag) => String(tag.id ?? "") === tab.tag));
}

export function groupLibraryRows(rows: RowSpec[], groupBy?: LibraryGroupBySpec): Array<{ key: string; rows: RowSpec[]; collapsed: boolean; grouped: boolean }> {
    if (!groupBy) {
        return rows.map((row) => ({ key: "", rows: [row], collapsed: false, grouped: false }));
    }
    const minCount = groupBy.minCount ?? 3;
    const excluded = new Set(groupBy.exclude ?? []);
    const buckets = new Map<string, RowSpec[]>();
    for (const row of rows) {
        const value = String(row.values?.[groupBy.value] ?? "");
        if (excluded.has(value)) continue;
        const list = buckets.get(value) ?? [];
        list.push(row);
        buckets.set(value, list);
    }
    const emitted = new Set<string>();
    const result: Array<{ key: string; rows: RowSpec[]; collapsed: boolean; grouped: boolean }> = [];
    for (const row of rows) {
        const value = String(row.values?.[groupBy.value] ?? "");
        const items = excluded.has(value) ? undefined : buckets.get(value);
        if (!items || items.length < minCount) {
            result.push({ key: "", rows: [row], collapsed: false, grouped: false });
            continue;
        }
        if (emitted.has(value)) continue;
        emitted.add(value);
        result.push({
            key: value,
            rows: items,
            collapsed: !groupBy.alwaysExpanded,
            grouped: true,
        });
    }
    return result;
}

export function renderLibraryList(control: ControlSpec, context: CommandContext, location: ManifestLocation, invocations: ActionInvocations = new Map(), headerActions = "", preview = false) {
    const listed = withoutRemovedRows(control, modeRows(control, state.manifest, state.uiMode));
    const key = `control:${control.id}`;
    const activeTab = activeLibraryTab(control, context, state.libraryTabs.get(key));
    const hide = control.hideRows as { label?: unknown; tooltip?: unknown; tags?: unknown; advancedOnly?: boolean } | undefined;
    const hideTagList = Array.isArray(hide?.tags) ? hide.tags.map(String) : [];
    const tabTags = new Set((control.tabs ?? []).map((t) => t.tag).filter(Boolean));
    const hideOverlapsTab = hideTagList.length > 0 && hideTagList.every((t) => tabTags.has(t));
    const showHide = Boolean((!activeTab || !hideOverlapsTab) && listed.length && hide && typeof hide.label === "string" && isShownInUIMode(hide, state.uiMode));
    const hiddenTags = showHide ? hiddenRowTags(control, state.libraryHideRows.get(key)) : [];
    const baseRows = hiddenTags.length
        ? listed.filter((row) => !(row.tags ?? []).some((tag) => hiddenTags.includes(String(tag.id ?? ""))))
        : listed;
    const tabRows = filterRowsByTab(baseRows, activeTab);
    const allModeColumns = (control.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const optionalColumns = allModeColumns.filter((column) => Boolean(column.optional));
    const visibleOptional = state.libraryVisibleColumns.get(key) ?? new Set<string>();
    const columns = allModeColumns.filter((column) => !column.optional || visibleOptional.has(column.id));
    const sort = state.librarySorts.get(key);
    const rows = sortedRows(tabRows, columns, sort);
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
    const DATA_DATASET_ID: Record<string, string> = {
        "annotation-vcf": "microarray-targets",
        "ancestry-reference": "ancestry",
        "yleaf-tables": "yleaf",
        "haplogrep-trees": "haplogrep",
    };
    const activeRowTransfer = (row: RowSpec) => {
        const ref = String(row.values?.ref ?? "").trim();
        const code = String(row.values?.code ?? "").trim();
        const finalFile = String(row.values?.final ?? "").trim();
        const baseId = row.id.replace(/:.*$/, "");
        const splitDataset = String(row.values?.split_dataset ?? "").trim();
        const datasetToken = control.id === "reference_data" ? (splitDataset || DATA_DATASET_ID[baseId] || baseId) : "";
        const splitBuild = String(row.values?.split_build ?? "").trim();
        const toolToken = control.id === "tools" ? String(row.values?.tool ?? row.id ?? "").trim() : "";
        if (!ref && !code && !finalFile && !datasetToken && !toolToken) return undefined;
        const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        const datasetRe = datasetToken
            ? new RegExp(`\\bdata\\s+(?:get|remove|check)\\s+${escapeRe(datasetToken)}(?:\\s|$)`)
            : undefined;
        const toolRe = toolToken
            ? new RegExp(`\\btools\\s+(?:get|install|remove)\\s+${escapeRe(toolToken)}(?:\\s|$)`)
            : undefined;
        return state.terminalEntries.find((entry) => {
            if (entry.kind !== "command" || !runningJobControls.has(entry.id)) return false;
            const hay = `${entry.command ?? ""} ${entry.title ?? ""}`;
            if (ref && hay.includes(ref)) return true;
            if (finalFile && hay.includes(finalFile)) return true;
            if (code && new RegExp(`(?:^|\\s)${escapeRe(code)}(?:\\s|$)`).test(hay)) return true;
            if (datasetRe && datasetRe.test(hay)) {
                if (splitBuild && !new RegExp(`--build\\s+${escapeRe(splitBuild)}(?:\\s|$)`).test(hay)) return false;
                return true;
            }
            if (toolRe && toolRe.test(hay)) return true;
            return false;
        });
    };
    const renderRowTransferProgress = (entry: { id: string; body?: string; command?: string }) => {
        const info = parseTransferProgress(entry.body, entry.command);
        const bar = info.pct !== null
            ? `<span class="library-progress-track" aria-hidden="true"><span class="library-progress-fill" style="width:${info.pct.toFixed(1)}%"></span></span>`
            : `<span class="library-progress-track indeterminate" aria-hidden="true"><span class="library-progress-fill"></span></span>`;
        return `<div class="library-row-transfer-bar" data-transfer-entry-id="${escapeAttribute(entry.id)}" role="status">${bar}<span class="library-transfer-progress">${escapeHTML(info.label)}</span></div>`;
    };
    const effectiveRowAndContext = (row: RowSpec): { effectiveRow: RowSpec; contextForRow: CommandContext } => {
        const base = rowContext(context, row);
        const saved = state.libraryRowOptions.get(row.id) ?? {};
        const merged: ValueMap = { ...(base.rowValues ?? {}) };
        for (const action of rowActions) {
            const opt = action.rowOption;
            if (opt) {
                merged[opt.key] = saved[opt.key] ?? opt.default ?? opt.options[0]?.id ?? "";
            }
        }
        const selectedBuild = String(merged.build ?? "").trim();
        const selectedRelease = String(merged.release ?? "").trim();
        let effectiveStatus = row.status;
        let effectiveValues = row.values;
        if (selectedBuild && row.values) {
            const buildStatus = row.values[`status_${selectedBuild}`];
            const buildSize = row.values[`size_${selectedBuild}`];
            if (typeof buildStatus === "string" && buildStatus) {
                effectiveStatus = buildStatus;
                merged.status = buildStatus;
            }
            if (typeof buildSize === "string" && buildSize) {
                effectiveValues = { ...(effectiveValues ?? row.values), size: buildSize };
                merged.size = buildSize;
            }
        }
        if (selectedRelease && row.values) {
            const relStatus = row.values[`status_${selectedRelease}`];
            const relSize = row.values[`size_${selectedRelease}`];
            if (typeof relStatus === "string" && relStatus) {
                effectiveStatus = relStatus;
                merged.status = relStatus;
            }
            if (typeof relSize === "string" && relSize) {
                effectiveValues = { ...(effectiveValues ?? row.values), size: relSize };
                merged.size = relSize;
            }
        }
        const effectiveRow: RowSpec = effectiveStatus !== row.status || effectiveValues !== row.values
            ? {
                ...row,
                ...(effectiveStatus !== undefined ? { status: effectiveStatus } : {}),
                ...(effectiveValues !== undefined ? { values: effectiveValues } : {}),
            }
            : row;
        return { effectiveRow, contextForRow: { ...base, rowValues: merged } };
    };
    const renderRowOptionControls = (actions: typeof rowActions, row: RowSpec, contextForRow: CommandContext, targetColumn?: string): string => {
        if (preview) return "";
        const controls: string[] = [];
        const seenKeys = new Set<string>();
        for (const action of actions) {
            const opt = action.rowOption;
            if (!opt || seenKeys.has(opt.key)) continue;
            if ((opt.column ?? "") !== (targetColumn ?? "")) continue;
            if (!(action.visibleWhen ?? []).every((cond) => conditionMatches(cond, contextForRow))) continue;
            seenKeys.add(opt.key);
            const currentVal = String(contextForRow.rowValues?.[opt.key] ?? opt.default ?? "");
            controls.push(
                `<select class="library-row-select" aria-label="${escapeAttribute(opt.key)}" data-library-row-option-row="${escapeAttribute(row.id)}" data-library-row-option-key="${escapeAttribute(opt.key)}">${opt.options
                    .map((choice) => `<option value="${escapeAttribute(choice.id)}"${choice.id === currentVal ? " selected" : ""}>${escapeHTML(choice.title)}</option>`)
                    .join("")}</select>`,
            );
        }
        return controls.join("");
    };
    const actionCell = (actions: typeof rowActions, row: RowSpec, contextForRow: CommandContext, className: string, allowTransfer: boolean, running?: ReturnType<typeof activeRowTransfer>) => {
        if (preview) {
            return `<td class="${className}"></td>`;
        }
        if (allowTransfer && running) {
            return `<td class="${className}"><div class="library-row-transfer">${renderStopJob(running)}</div></td>`;
        }
        const selects = allowTransfer ? renderRowOptionControls(actions, row, contextForRow) : "";
        return `<td class="${className}"><div class="row-actions">${renderActions(actions.map((action) => actionTitledForUIMode(action, state.uiMode)), contextForRow, location, true, invocations, undefined, false, true)}</div>${selects ? `<div class="library-row-select-wrap">${selects}</div>` : ""}</td>`;
    };
    const filter = state.libraryFilters.get(key) ?? "";
    const selectedID = control.selectedField ? String(state.fieldValues[control.selectedField] ?? "").trim() : "";
    const matches = rows.filter((row) => rowMatchesFilter(rowFilterText(row, columns), filter)).length;
    const suppressTag = activeTab?.tag && activeTab.tag !== "needed" ? activeTab.tag : undefined;
    const renderDataRow = (row: RowSpec, extraClass = "", options: { hideSizeAndActions?: boolean; envGroup?: string } = {}) => {
        const { effectiveRow, contextForRow } = effectiveRowAndContext(row);
        const running = options.hideSizeAndActions ? undefined : activeRowTransfer(effectiveRow);
        const filterText = rowFilterText(effectiveRow, columns);
        const isSelected = Boolean(selectedID && (effectiveRow.id === selectedID || String(effectiveRow.values?.id ?? "") === selectedID));
        const rowClass = [extraClass, isSelected ? "library-row-selected" : ""].filter(Boolean).join(" ");
        const envAttr = options.envGroup ? ` data-env-group="${escapeAttribute(options.envGroup)}"` : "";
        return `<tr${rowClass ? ` class="${rowClass}"` : ""}${isSelected ? ' aria-current="true"' : ""}${envAttr} data-filter-text="${escapeAttribute(filterText)}" ${rowMatchesFilter(filterText, filter) ? "" : "hidden"}>
                      ${selectable ? checkCell(effectiveRow) : ""}
                      ${leadingActions.length ? actionCell(leadingActions, effectiveRow, contextForRow, "row-actions-leading", false) : ""}
                      ${columns.map((column) => {
                          if (options.hideSizeAndActions && column.id === "size") {
                              return `<td><span class="library-cell-muted">—</span></td>`;
                          }
                          const cellOption = renderRowOptionControls(trailingActions, effectiveRow, contextForRow, column.id);
                          const transferHtml = column.id === "name" && running ? renderRowTransferProgress(running) : "";
                          return `<td>${renderRowCell(effectiveRow, column, suppressTag, isSelected)}${transferHtml}${cellOption ? `<div class="library-cell-option">${cellOption}</div>` : ""}</td>`;
                      }).join("")}
                      ${trailingActions.length
                          ? options.hideSizeAndActions
                              ? `<td><span class="library-cell-muted">—</span></td>`
                              : actionCell(trailingActions, effectiveRow, contextForRow, "", true, running)
                          : ""}
                    </tr>`;
    };
    const tabsHtml = activeTab && control.tabs?.length
        ? `<div class="library-tabs" role="tablist" aria-label="${escapeAttribute(control.label)}">
            ${control.tabs.map((tab) => {
                const count = filterRowsByTab(baseRows, tab).length;
                const selected = tab.id === activeTab.id;
                return `<button type="button" role="tab" class="library-tab${selected ? " active" : ""}" aria-selected="${selected}" data-library-tab="${escapeAttribute(key)}" data-library-tab-id="${escapeAttribute(tab.id)}">${escapeHTML(displayLabel(tab.label))} <span class="library-tab-count">${count}</span></button>`;
            }).join("")}
          </div>`
        : "";
    const colSpanBeforeSize = Math.max(1, columns.length + (leadingActions.length ? 1 : 0) - 1);
    const useGrouping = Boolean(control.groupBy && (!sort) && (control.groupBy.alwaysExpanded || !filter.trim()));
    const bodyHtml = useGrouping && control.groupBy
        ? groupLibraryRows(rows, control.groupBy).map(({ key: groupValue, rows: groupItems, collapsed, grouped }) => {
            if (!grouped) {
                return groupItems.map((row) => renderDataRow(row)).join("");
            }
            if (control.groupBy?.sharedAction) {
                const label = control.groupBy.labelFormat
                    ? control.groupBy.labelFormat.replace("%{group}", groupValue)
                    : displayLabel(control.groupBy.labels?.[groupValue] ?? (groupValue || "Other"));
                const repRow = groupItems.find((r) => r.values?.action === "uninstall")
                    ?? groupItems.find((r) => r.values?.action === "install" || r.values?.action === "install-licensed")
                    ?? groupItems.find((r) => r.values?.action === "manual" || r.values?.action === "unavailable")
                    ?? groupItems[0]!;
                const { effectiveRow: repEffective, contextForRow: repContext } = effectiveRowAndContext(repRow);
                const sharedSize = String(repEffective.values?.size ?? groupItems.map((r) => r.values?.size).find((s) => typeof s === "string" && s.trim()) ?? "");
                const groupRunning = groupItems.map(activeRowTransfer).find(Boolean);
                const anyVisible = groupItems.some((item) => rowMatchesFilter(rowFilterText(item, columns), filter));
                const groupHeader = `<tr class="library-group-row library-env-group" data-env-group-header="${escapeAttribute(groupValue)}"${anyVisible ? "" : " hidden"}>
                    ${selectable ? "<td></td>" : ""}
                    <td colspan="${colSpanBeforeSize}" class="library-group-cell">
                      <div class="library-env-group-heading">
                        <span class="library-env-group-title">${escapeHTML(label)}</span>
                        <span class="pill secondary">${groupItems.length}</span>
                      </div>
                      ${groupRunning ? renderRowTransferProgress(groupRunning) : ""}
                    </td>
                    <td class="library-group-size">${escapeHTML(sharedSize)}</td>
                    ${trailingActions.length ? actionCell(trailingActions, repEffective, repContext, "", true, groupRunning) : ""}
                  </tr>`;
                return groupHeader + groupItems.map((row) => renderDataRow(row, "library-group-member library-env-member", { hideSizeAndActions: true, envGroup: groupValue })).join("");
            }
            const expandKey = `${key}:${activeTab?.id ?? "all"}:${groupValue}`;
            const expanded = !collapsed || state.libraryExpandedGroups.has(expandKey);
            const label = displayLabel(control.groupBy?.labels?.[groupValue] ?? (groupValue || "Other"));
            const groupValues = selectable ? groupItems.map(rowValue).filter(Boolean) : [];
            const allGroupChecked = groupValues.length > 0 && groupValues.every((v) => checked.has(v));
            const sizeField = control.groupBy?.sizeValue;
            const totalBytes = groupItems.reduce((sum, item) => {
                const fromField = sizeField ? parseSizeBytes(item.values?.[sizeField]) : 0;
                return sum + (fromField || parseSizeBytes(item.values?.size));
            }, 0);
            const hasFilter = Boolean(filter.trim());
            const visibleMembers = hasFilter
                ? groupItems.filter((row) => rowMatchesFilter(rowFilterText(row, columns), filter))
                : groupItems;
            if (hasFilter && !visibleMembers.length) return "";
            const showMembers = expanded || hasFilter;
            const totalSize = totalBytes > 0 ? formatGroupBytes(totalBytes) : "";
            const groupHeader = `<tr class="library-group-row" data-library-group-toggle="${escapeAttribute(expandKey)}" aria-expanded="${showMembers}">
                ${selectable ? `<td class="row-check"><input type="checkbox" data-library-select-group="${escapeAttribute(selectable.field)}" data-group-values="${escapeAttribute(groupValues.join("\n"))}" aria-label="${escapeAttribute(label)}" ${allGroupChecked ? "checked" : ""}></td>` : ""}
                <td colspan="${colSpanBeforeSize}" class="library-group-cell">
                  <button type="button" class="library-group-button" data-library-group-toggle="${escapeAttribute(expandKey)}" aria-expanded="${showMembers}">
                    <span class="library-group-chevron" aria-hidden="true">${showMembers ? "▾" : "▸"}</span>
                    <span class="library-group-label">${escapeHTML(label)}</span>
                    <span class="pill secondary">${visibleMembers.length}</span>
                  </button>
                </td>
                <td class="library-group-size">${escapeHTML(totalSize)}</td>
                ${trailingActions.length ? "<td></td>" : ""}
              </tr>`;
            return showMembers
                ? groupHeader + visibleMembers.map((row) => renderDataRow(row, "library-group-member")).join("")
                : groupHeader;
        }).join("")
        : rows.map((row) => renderDataRow(row)).join("");
    const columnTogglesHtml = optionalColumns.length && listed.length
        ? `<span class="library-column-toggles" role="group" aria-label="Show optional columns">
            <span class="library-column-toggles-label">Show:</span>
            ${optionalColumns.map((col) => {
                const active = visibleOptional.has(col.id);
                return `<button type="button" class="library-col-toggle${active ? " active" : ""}" aria-pressed="${active}" data-library-col-toggle="${escapeAttribute(key)}" data-col-id="${escapeAttribute(col.id)}">${escapeHTML(String(col.title ?? col.id))}</button>`;
            }).join("")}
          </span>`
        : "";
    const factsHtml = renderLibraryFacts(control.facts);
    const togglesInTopBar = Boolean(tabsHtml && columnTogglesHtml);
    const hasTopBar = Boolean(factsHtml || tabsHtml);
    return `
    <div class="library-list">
      ${hasTopBar ? `<div class="library-facts-row">${factsHtml}${tabsHtml}${togglesInTopBar ? columnTogglesHtml : ""}</div>` : ""}
      <div class="library-list-header">
        <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
        ${listed.length
        ? `<input type="search" class="library-filter" data-library-filter="${escapeAttribute(key)}"
              value="${escapeAttribute(filter)}" placeholder="${escapeAttribute(state.labels.libraryFilterLabel)}"
              aria-label="${escapeAttribute(state.labels.libraryFilterLabel)}">
          ${renderDefaultSortButton(key, sort)}`
        : ""}
        ${!togglesInTopBar ? columnTogglesHtml : ""}
        ${showHide
        ? `<label class="library-hide-rows"><input type="checkbox" data-library-hide-rows="${escapeAttribute(key)}" ${hiddenTags.length ? "checked" : ""}> ${escapeHTML(String(hide?.label ?? ""))}${typeof hide?.tooltip === "string" ? renderTooltip(hide.tooltip) : ""}</label>`
        : ""}
        ${headerActions ? `<div class="row-actions">${headerActions}</div>` : ""}
      </div>
      ${preview ? renderLoadingInline(state.labels.loadingTitle) : ""}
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
        .filter((fact) => fact !== null && typeof fact === "object")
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

export function renderRowCell(row: RowSpec, column: RowColumnSpec, suppressTag?: string, isSelected = false) {
    const value = column.id === "name" ? row.title ?? row.values?.[column.id] ?? row.id : column.id === "status" ? localizedStatus(row.status ?? row.values?.status ?? "") : row.values?.[column.id] ?? "";
    const valueTooltip = typeof column.valueTooltip === "string" ? String(row.values?.[column.valueTooltip] ?? "").trim() : "";
    const hover = valueTooltip ? ` tabindex="0" data-tooltip="${escapeAttribute(valueTooltip)}"` : "";
    if (column.id === "build" || column.id === "tag") {
        const style = buildTagStyle(value);
        return style ? `<div><span class="pill build ${style}"${hover}>${escapeHTML(value)}</span></div>` : "<div></div>";
    }
    const tags = column.id === "name"
        ? [
            isSelected ? `<span class="pill primary library-selected-pill">✓ Selected</span>` : "",
            row.status ? `<span class="pill ${tagStyle(row.status)}">${escapeHTML(localizedStatus(row.status))}</span>` : "",
            ...(row.tags ?? [])
                .filter((tag) => !suppressTag || String(tag.id ?? "") !== suppressTag)
                .map((tag) => `<span class="pill ${escapeAttribute(tag.style ?? "secondary")}">${escapeHTML(localizedTag(tag))}</span>`),
        ].join("")
        : "";
    const rawTooltip = column.id === "name" ? row.tooltip?.trim() : valueTooltip;
    const isExpandableDetails = Boolean(
        column.id === "name"
        && rawTooltip
        && /\n(?:Source|Organization|License):/i.test(rawTooltip),
    );
    const label = rawTooltip && !isExpandableDetails
        ? `<span class="row-name-tooltip" tabindex="0" data-tooltip="${escapeAttribute(rawTooltip)}">${escapeHTML(value)}</span>`
        : escapeHTML(value);
    const detailsHtml = isExpandableDetails && rawTooltip
        ? `<details class="library-row-details"><summary>Details</summary><div class="library-row-details-body">${rawTooltip
            .split(/\n+/)
            .map((line) => line.trim())
            .filter(Boolean)
            .map((line) => {
                const match = line.match(/^(Source|Organization|License):\s*(.*)$/i);
                return match
                    ? `<small class="library-detail-line"><strong>${escapeHTML(match[1])}:</strong> ${escapeHTML(match[2])}</small>`
                    : `<small class="library-detail-line">${escapeHTML(line)}</small>`;
            })
            .join("")}</div></details>`
        : "";
    const detail = typeof column.detail === "string" ? String(row.values?.[column.detail] ?? "").trim() : "";
    const sublineHtml = isExpandableDetails
        ? `<div class="library-row-subline">${detailsHtml}${tags ? `<span class="pill-row">${tags}</span>` : ""}</div>`
        : `${tags ? `<div class="pill-row">${tags}</div>` : ""}`;
    return `<div>${label}${detail ? `<div class="cell-detail">${escapeHTML(detail)}</div>` : ""}${sublineHtml}</div>`;
}
