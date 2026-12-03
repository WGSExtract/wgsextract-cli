import { persistsFieldValue } from "../../../shared/rendering-controls.js";
import type { BundlePage, ControlSpec, PageSection } from "../../../shared/types.js";
import { visibleControls, visibleSections } from "../../../shared/ui-mode.js";
import { state } from "./state.js";

export function isSectionCollapsible(section: PageSection): boolean {
    return !section.pageLink && (state.uiMode === "advanced" || section.collapsed === true) && Boolean(section.title) && section.subsection !== true && section.collapsible !== false;
}

export function sectionExpansionKey(page: BundlePage, section: PageSection): string {
    return `${page.id}/${String(section.id ?? "")}`;
}

export function explicitSectionExpansion(key: string): boolean | undefined {
    if (state.uiMode === "basic") return state.toggledSections.has(key) || undefined;
    return Object.hasOwn(state.sectionExpansion, key) ? state.sectionExpansion[key] : undefined;
}

function continuingControls(sections: PageSection[], index: number): ControlSpec[] {
    const controls: ControlSpec[] = [];
    for (const child of sections.slice(index + 1)) {
        if (child.subsection !== true) break;
        controls.push(...visibleControls(child, state.uiMode));
    }
    return controls;
}

export function isSectionExpanded(page: BundlePage, section: PageSection, subsectionControls?: ControlSpec[]): boolean {
    if (!isSectionCollapsible(section)) return true;
    const key = sectionExpansionKey(page, section);
    const explicit = explicitSectionExpansion(key);
    if (state.uiMode === "basic") return (section.collapsible === "open") !== (explicit === true);
    if (explicit !== undefined) return explicit;
    if (section.collapsible === "open" || state.autoExpandedSections.has(key)) return true;
    if (!subsectionControls) {
        const sections = visibleSections(page, state.uiMode);
        const index = sections.indexOf(section);
        subsectionControls = index < 0 ? [] : continuingControls(sections, index);
    }
    const filled = [...visibleControls(section, state.uiMode), ...subsectionControls]
        .some(hasFilledInput);
    // Clearing the last value must not close the section while the user is editing it.
    if (filled) state.autoExpandedSections.add(key);
    return filled;
}

function hasFilledInput(control: ControlSpec): boolean {
    if (control.kind === "checkboxGroup") {
        const selected = state.checkedOptions[control.id];
        if (!selected?.size) return false;
        const defaults = (control.options ?? []).filter((option) => option.selected).map((option) => option.id);
        return selected.size !== defaults.length || defaults.some((id) => !selected.has(id));
    }
    if (!persistsFieldValue(control.kind) || state.autoFilledFieldIDs.has(control.id)) return false;
    const value = state.fieldValues[control.id];
    return value != null && value !== control.value && (typeof value !== "string" || value.trim() !== "") && value !== false;
}
