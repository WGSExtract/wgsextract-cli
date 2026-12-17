import type { ActionSpec, CommandContext, ControlOption, ControlSpec, DataSourcePayload, ManifestLocation } from "../../../../shared/types.js";
import { isShownInUIMode, visibleActions } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { formatLabel, renderTooltip } from "../model.js";
import { state } from "../state.js";
import { renderActions } from "./actions.js";

/** One tool's state as the matrix's data source reports it (the bundle's `tools list` transform). */
interface ToolState {
    status?: string;
    canInstall?: boolean;
    note?: string;
}

/** The row controls and actions a section's checkbox matrices show, which the section therefore leaves out. */
export function matrixClaims(controls: readonly ControlSpec[]): { rows: Set<string>; actions: Set<string> } {
    const rows = new Set<string>();
    const actions = new Set<string>();
    const byID = new Map(controls.map((control) => [control.id, control]));
    for (const matrix of controls) {
        if (matrix.kind !== "checkboxMatrix") continue;
        for (const id of matrixRowIDs(matrix)) {
            rows.add(id);
            const action = byID.get(id)?.action;
            if (typeof action === "string" && action) actions.add(action);
        }
    }
    return { rows, actions };
}

function matrixRowIDs(matrix: ControlSpec): string[] {
    return Array.isArray(matrix.matrixRows) ? matrix.matrixRows.map(String) : [];
}

/**
 * A table of checkbox groups: one row per group (a tool), its action's button first, then one column per option id
 * (a variant type). A group without an option for a column leaves that cell empty, so only what the tool can do
 * is offered. A row whose `tools` are none of them installed is greyed out, its checkboxes and button disabled, and
 * says why: the CLI's `tools list` decides whether the tool can be installed here.
 */
export function renderCheckboxMatrix(
    matrix: ControlSpec,
    shownControls: readonly ControlSpec[],
    context: CommandContext,
    location: ManifestLocation,
    invocations: ActionInvocations,
    payload: DataSourcePayload | undefined,
): string {
    const shown = new Map(shownControls.map((control) => [control.id, control]));
    // Rows Basic mode hides aren't among the shown controls, so they drop out here.
    const rows = matrixRowIDs(matrix).flatMap((id) => shown.get(id) ?? []);
    const columns = (matrix.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const tools = toolStates(payload);
    const actions = sectionActions(location);
    const header = `<tr><th scope="col">${escapeHTML(String(matrix.rowHeader ?? ""))}</th>${columns
        .map((column) => `<th scope="col">${escapeHTML(String(column.title ?? column.id))}${renderTooltip(column.tooltip)}</th>`)
        .join("")}</tr>`;
    const body = rows.map((row) => {
        const unavailable = tools ? unavailableReason(matrix, row, tools) : undefined;
        const selected = state.checkedOptions[row.id] ?? new Set((row.options ?? []).filter((option) => option.selected).map((option) => option.id));
        const options = new Map((row.options ?? []).filter((option) => isShownInUIMode(option, state.uiMode)).map((option) => [option.id, option]));
        const cells = columns.map((column) => {
            const option = options.get(column.id);
            return `<td>${option ? renderCell(row, option, selected.has(option.id), unavailable) : ""}</td>`;
        }).join("");
        // The row's button names the tool and runs it; a row without one shows its name.
        const action = actions.get(String(row.action ?? ""));
        const name = action
            ? renderActions([action], context, location, true, invocations, unavailable, false, true)
            : `${escapeHTML(String(row.label ?? row.id))}${renderTooltip(row.tooltip)}`;
        return `
        <tr${unavailable ? ` class="disabled"` : ""}>
          <th scope="row">${name}</th>
          ${cells}
        </tr>`;
    }).join("");
    return `
    <fieldset class="checkbox-matrix">
      <legend>${escapeHTML(matrix.label)}${renderTooltip(matrix.tooltip)}</legend>
      <table class="checkbox-matrix-table">
        <thead>${header}</thead>
        <tbody>${body}</tbody>
      </table>
    </fieldset>`;
}

function renderCell(row: ControlSpec, option: ControlOption, checked: boolean, unavailable: string | undefined): string {
    const title = escapeAttribute(`${row.label ?? row.id} ${option.title ?? option.id}`);
    // A fixed cell's types always toggle together for its caller; keep it clickable when installed so users can
    // re-enable an individual caller after Deselect All.
    if (option.fixed === true) {
        const why = unavailable ?? String(option.disabledTooltip ?? "");
        return `<label class="fixed${unavailable ? " disabled" : ""}"${why ? ` data-tooltip="${escapeAttribute(why)}" tabindex="0"` : ""}><input type="checkbox" data-check-group="${escapeAttribute(row.id)}" value="${escapeAttribute(option.id)}" data-check-fixed="true" aria-label="${title}"${checked ? " checked" : ""}${unavailable ? " disabled" : ""}></label>`;
    }
    return `<label${unavailable ? ` class="disabled"` : ""}><input type="checkbox" data-check-group="${escapeAttribute(row.id)}" value="${escapeAttribute(option.id)}" aria-label="${title}"${checked ? " checked" : ""}${unavailable ? " disabled" : ""}></label>`;
}

/** The section's actions by id, titled for the current mode; those Basic mode hides are missing. */
function sectionActions(location: ManifestLocation): Map<string, ActionSpec> {
    const page = state.manifest?.pages.find((candidate) => candidate.id === location.pageID);
    const section = page?.sections?.find((candidate) => candidate.id === location.sectionID);
    return new Map(visibleActions(section?.actions, state.uiMode).map((action) => [String(action.id ?? ""), action]));
}

function toolStates(payload: DataSourcePayload | undefined): Map<string, ToolState> | undefined {
    const tools = payload?.tools;
    if (tools == null || typeof tools !== "object" || Array.isArray(tools)) return undefined;
    return new Map(Object.entries(tools as Record<string, ToolState>));
}

/**
 * Why a row can't run here, or undefined when one of its tools is installed (or it names none). Of its missing
 * tools, one tools install can install wins, then the CLI's reason one can't run on this computer. A row with
 * containerFallback (a caller the CLI can also run in Docker or Parabricks, which tools list doesn't report) is
 * greyed out only when every tool can't run on this computer.
 */
export function unavailableReason(matrix: ControlSpec, row: ControlSpec, tools: Map<string, ToolState>): string | undefined {
    const names = Array.isArray(row.tools) ? row.tools.map(String) : [];
    const states = names.flatMap((name) => tools.get(name) ?? []);
    if (!names.length || states.length < names.length || states.some((tool) => tool.status === "installed")) {
        return undefined;
    }
    if (row.containerFallback === true && states.some((tool) => tool.status !== "unavailable")) {
        return undefined;
    }
    const installable = states.find((tool) => tool.canInstall === true);
    const unavailable = states.find((tool) => tool.status === "unavailable");
    const [template, tool] = installable
        ? [matrix.installTooltip, installable]
        : unavailable
            ? [matrix.unavailableTooltip, unavailable]
            : [matrix.missingTooltip, states.find((candidate) => candidate.note) ?? states[0]];
    return formatLabel(template, { tool: String(row.label ?? row.id), note: tool?.note ?? "" }).trim();
}
