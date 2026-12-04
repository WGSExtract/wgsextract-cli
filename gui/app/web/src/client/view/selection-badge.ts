import { escapeAttribute, escapeHTML } from "../dom.js";
import { renderIcon } from "../model.js";
import { state } from "../state.js";

/**
 * The manifest's selection (WGS Extract: the My Genomes entry being worked on) above the Basic / Advanced switch:
 * its name opens the selection's page; × clears it. Nothing while nothing is selected.
 */
export function renderSelectionBadge() {
    const selection = state.manifest?.selection;
    const value = selection ? String(state.fieldValues[selection.field] ?? "").trim() : "";
    if (!selection || !value) {
        return "";
    }
    const tooltip = (selection.tooltip ?? "{{value}}").replaceAll("{{value}}", value);
    const clear = selection.clearTitle ?? "";
    const open = selection.page
        ? `data-page-id="${escapeAttribute(selection.page)}"`
        : "disabled";
    return `
    <div class="selection-badge" role="status">
      <button type="button" class="selection-badge-name" ${open} title="${escapeAttribute(tooltip)}">
        <span class="nav-icon" aria-hidden="true">${renderIcon("person", "👤", "👤")}</span><span>${escapeHTML(value)}</span>
      </button>
      <button type="button" class="selection-badge-clear" data-selection-clear title="${escapeAttribute(clear)}" aria-label="${escapeAttribute(clear)}">×</button>
    </div>
  `;
}
