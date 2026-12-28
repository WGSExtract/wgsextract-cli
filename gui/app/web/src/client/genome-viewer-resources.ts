import { escapeAttribute, escapeHTML } from "./dom.js";

export function viewerResourcePill(resource: string, build: string, name: string, installed: boolean, tooltipText: string, scopedMissingLabel?: string): string {
    if (!installed && scopedMissingLabel !== undefined) {
        return `<span class="viewer-resource-notice">${escapeHTML(tooltipText || `${name}: ${scopedMissingLabel}`)}</span>`;
    }
    if (installed) {
        return `<button type="button" class="viewer-resource-pill installed" aria-disabled="true" data-tip="${escapeAttribute(tooltipText)}" title="${escapeAttribute(tooltipText)}">Installed ${escapeHTML(name)}</button>`;
    }
    const firstSentence = tooltipText.split(/(?<=\.)\s+/)[0]?.trim() ?? "";
    const prefix = firstSentence ? `${firstSentence} ` : `${name} is not installed. `;
    const tip = `${prefix}Click this button to install and reload now, or download it via Reference Data and reload the page.`;
    return `<button type="button" class="viewer-resource-pill missing" data-viewer-install="${escapeAttribute(resource)}" data-viewer-build="${escapeAttribute(build)}" data-tip="${escapeAttribute(tip)}" title="${escapeAttribute(tip)}">Missing ${escapeHTML(name)}</button>`;
}
