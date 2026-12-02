import { actionCertification, certificationEvidenceUrl } from "../../../../shared/command-certification.js";
import type { ActionSpec, StringMap } from "../../../../shared/types.js";
import { escapeAttribute, escapeHTML } from "../dom.js";

const color = { Certified: "success", Validated: "primary", Tested: "", Experimental: "warning" };

export function renderCertificationBadge(action: ActionSpec, focusKey: string, strings: StringMap = {}) {
    const certification = actionCertification(action);
    if (!certification) return undefined;
    const { path, level } = certification;
    const label = strings[`${level}.label`] ?? level;
    const tooltip = strings[`${level}.tooltip`] ?? "";
    const href = certificationEvidenceUrl(path);
    if (!href) return undefined;
    const name = action.title ? `${action.title}: ${label}` : label;
    return {
        description: [label, tooltip].filter(Boolean).join(" — "),
        html: `<a class="pill certification-badge ${color[level]}" href="${escapeAttribute(href.href)}" tabindex="-1" target="_blank" rel="noopener noreferrer" aria-label="${escapeAttribute(name)}" data-certification-command="${escapeAttribute(path)}" data-certification-focus="${escapeAttribute(focusKey)}" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(label)}</a>`,
    };
}
