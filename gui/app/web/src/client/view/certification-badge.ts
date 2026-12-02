import { actionCertification } from "../../../../shared/command-certification.js";
import type { ActionSpec, StringMap } from "../../../../shared/types.js";
import type { UIMode } from "../../../../shared/ui-mode.js";
import { escapeAttribute, escapeHTML } from "../dom.js";

const color = { Certified: "success", Validated: "primary", Tested: "", Experimental: "warning" };

export function certificationDetails(action: ActionSpec, strings: StringMap) {
    const certification = actionCertification(action);
    if (!certification) return undefined;
    const { path, level } = certification;
    const label = strings[`${level}.label`] ?? level;
    const tooltip = strings[`${level}.tooltip`] ?? "";
    return { path, level, label, tooltip, name: action.title ? `${action.title}: ${label}` : label };
}

export function evidenceButtonAttributes(path: string, focusKey: string) {
    return `type="button" data-certification-command="${escapeAttribute(path)}" data-certification-focus="${escapeAttribute(focusKey)}"`;
}

export function renderCertificationBadge(action: ActionSpec, focusKey: string, mode: UIMode, strings: StringMap = {}) {
    const details = certificationDetails(action, strings);
    if (!details || (mode === "basic" && details.level !== "Experimental")) return undefined;
    const { path, level, label, tooltip, name } = details;
    return {
        description: [label, tooltip].filter(Boolean).join(" — "),
        html: `<button class="pill certification-badge ${color[level]}" ${evidenceButtonAttributes(path, focusKey)} tabindex="-1" aria-label="${escapeAttribute(name)}" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(label)}</button>`,
    };
}
