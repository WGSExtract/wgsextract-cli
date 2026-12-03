import type { ActionSpec } from "../../../../shared/types.js";
import { escapeHTML } from "../dom.js";
import { state } from "../state.js";
import { certificationDetails, evidenceButtonAttributes } from "./certification-badge.js";
import { renderDisclosureHeader } from "./section-header.js";
import { explicitSectionExpansion } from "../section-expansion.js";

/** One opt-in set of evidence links, including actions unavailable on this page. */
export function renderCertificationDirectory(pageID: string, actions: Iterable<ActionSpec>): string {
    const strings = state.labels.certificationStrings ?? {};
    const links = new Map<string, string>();
    for (const action of actions) {
        const details = certificationDetails(action, strings);
        if (!details) continue;
        const { path, name } = details;
        const key = JSON.stringify([pageID, path, name]);
        links.set(key, `<li><button ${evidenceButtonAttributes(path, key)}>${escapeHTML(name)}</button></li>`);
    }
    if (!links.size) return "";
    const toggleKey = `certification-directory:${pageID}`;
    const expanded = explicitSectionExpansion(toggleKey) === true;
    const title = strings.evidenceTitle ?? "Command certification evidence";
    return `<section class="card certification-directory${expanded ? "" : " collapsed"}" aria-labelledby="certification-directory-title">
      ${renderDisclosureHeader("certification-directory-title", escapeHTML(title), "certification-directory-body", toggleKey, expanded)}
      <ul id="certification-directory-body"${expanded ? "" : " hidden"}>${expanded ? [...links.values()].join("") : ""}</ul>
    </section>`;
}
