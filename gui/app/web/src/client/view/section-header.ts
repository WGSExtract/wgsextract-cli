import { escapeAttribute, escapeHTML } from "../dom.js";
import { renderIcon } from "../model.js";

export function renderDisclosureHeader(
    titleID: string,
    titleHTML: string,
    controlledIDs: string,
    toggleKey: string,
    expanded: boolean,
    subtitle?: unknown,
): string {
    const showSubtitle = expanded && subtitle;
    const icon = expanded ? renderIcon("chevron.up", undefined, "⌃") : renderIcon("chevron.down", undefined, "⌄");
    const subtitleID = escapeAttribute(`${titleID}-subtitle`);
    return `<header class="section-header">
      <h3 id="${escapeAttribute(titleID)}">
        <button type="button" class="section-toggle section-disclosure" data-section-toggle="${escapeAttribute(toggleKey)}" aria-expanded="${expanded}" aria-controls="${escapeAttribute(controlledIDs)}" aria-labelledby="${escapeAttribute(`${titleID}-label`)}"${showSubtitle ? ` aria-describedby="${subtitleID}"` : ""}>
          <span>
            <span id="${escapeAttribute(`${titleID}-label`)}">${titleHTML}</span>
            ${showSubtitle ? `<span class="section-subtitle" id="${subtitleID}">${escapeHTML(subtitle)}</span>` : ""}
          </span>
          <span class="section-chevron" aria-hidden="true">${icon}</span>
        </button>
      </h3>
    </header>`;
}
