import { optionDisabledReason } from "../../../../shared/rendering.js";
import type { CommandContext, ControlOption, ControlSpec } from "../../../../shared/types.js";
import { visibleOptions } from "../../../../shared/ui-mode.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { commandContext, displayOption, renderIconTitle, renderTooltip } from "../model.js";
import { state } from "../state.js";

export function renderCheckboxGroup(control: ControlSpec, context: CommandContext = commandContext()) {
    const selected = state.checkedOptions[control.id] ?? new Set((control.options ?? []).filter((option) => option.selected).map((option) => option.id));
    const options = visibleOptions(control.options, state.uiMode);
    // A lone checkbox named like its group needs no heading: its own name says it, with the tooltip beside it.
    const onlyOption = control.options?.length === 1 ? control.options[0] : undefined;
    const optionNamesGroup = onlyOption != null && sameLabel(displayOption(onlyOption), control.label);
    const optionSuffix = optionNamesGroup ? renderTooltip(control.tooltip) : "";
    const notes = usedFootnotes(control, options);
    const checkbox = (option: ControlOption) => {
        // A locked option stays permanently checked and cannot be unchecked (e.g. always-on YFull MTree).
        const locked = option.locked === true;
        // A disabled option shows unchecked and says on hover what makes it available.
        const disabled = locked ? "" : optionDisabledReason(option, context, state.labels.actionUnavailableTitle);
        const title = displayOption(option);
        const group = String(option.group ?? "").trim();
        const label = group && !sameLabel(group, title) ? ` aria-label="${escapeAttribute(`${group} ${title}`)}"` : "";
        const note = notes.find((candidate) => candidate.id === option.footnote);
        const description = note ? ` aria-describedby="${escapeAttribute(footnoteID(control, note))}"` : "";
        const isChecked = locked || (selected.has(option.id) && !disabled);
        const isDisabled = locked || Boolean(disabled);
        return `
              <label${disabled ? ` class="disabled" data-tooltip="${escapeAttribute(disabled)}" tabindex="0"` : ""}>
                <input type="checkbox" data-check-group="${escapeAttribute(control.id)}" value="${escapeAttribute(option.id)}"${label}${description} ${isChecked ? "checked" : ""}${isDisabled ? " disabled" : ""}>
                <span>${option.iconName || option.textIcon ? renderIconTitle(title, option.iconName, option.textIcon) : escapeHTML(title)}${footnoteMark(note)}${renderTooltip(option.tooltip)}${optionSuffix}</span>
              </label>`;
    };
    const body = control.layout === "rows"
        ? renderOptionRows(options, checkbox)
        : control.layout === "inline"
        ? `<div class="option-inline">${options.map(checkbox).join("")}</div>`
        : control.layout === "grid2"
        ? `<div class="option-grid option-grid-2">${options.map(checkbox).join("")}</div>`
        : groupedOptions(options)
            .map((group) => `
        <div class="option-group">
          ${group.title ? `<h4>${escapeHTML(group.title)}${renderTooltip(optionTooltip(group.options, "groupTooltip"))}</h4>` : ""}
          <div class="option-grid">${group.options.map(checkbox).join("")}</div>
        </div>`)
            .join("");
    return `
    <fieldset class="checkbox-group">
      ${optionNamesGroup ? "" : `<legend>${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</legend>`}
      ${body}
      ${renderFootnotes(control, notes)}
    </fieldset>
  `;
}
interface Footnote { id: string; text: string; number: number }

/**
 * The control's footnotes its shown options name, numbered in the order the control lists them, so a note keeps
 * its number (Build 36 is always 1) whichever options a mode shows.
 */
function usedFootnotes(control: ControlSpec, options: ControlOption[]): Footnote[] {
    const used = new Set(options.map((option) => option.footnote).filter((id): id is string => typeof id === "string"));
    const declared = Array.isArray(control.footnotes) ? control.footnotes as { id?: unknown; text?: unknown }[] : [];
    return declared
        .map((note, index) => ({ id: String(note.id ?? ""), text: String(note.text ?? ""), number: index + 1 }))
        .filter((note) => used.has(note.id));
}
function footnoteID(control: ControlSpec, note: Footnote): string {
    return `footnote-${control.id}-${note.number}`;
}
function footnoteMark(note: Footnote | undefined): string {
    return note ? `<sup class="footnote-ref" data-tooltip="${escapeAttribute(note.text)}" aria-hidden="true">${note.number}</sup>` : "";
}
function renderFootnotes(control: ControlSpec, notes: Footnote[]): string {
    return notes.length
        ? `<ol class="footnotes">${notes.map((note) => `<li id="${escapeAttribute(footnoteID(control, note))}"><sup aria-hidden="true">${note.number}</sup> ${escapeHTML(note.text)}</li>`).join("")}</ol>`
        : "";
}
/**
 * Rows layout: options sorted under category headings, one row per group with its name on the left and its checkboxes
 * in shared columns. Advanced-only options, whose names run longer, wrap onto a second line of the row.
 */
function renderOptionRows(options: ControlOption[], checkbox: (option: ControlOption) => string) {
    const categories: { title: string; groups: OptionGroup[] }[] = [];
    for (const option of options) {
        const title = String(option.category ?? "");
        let category = categories.find((candidate) => candidate.title === title);
        if (!category) {
            category = { title, groups: [] };
            categories.push(category);
        }
        const groupTitle = String(option.group ?? "");
        const group = category.groups.find((candidate) => candidate.title === groupTitle);
        if (group) {
            group.options.push(option);
        }
        else {
            category.groups.push({ title: groupTitle, options: [option] });
        }
    }
    return categories
        .map((category) => `
      <div class="option-category">
        ${category.title ? `<h4>${escapeHTML(category.title)}${renderTooltip(optionTooltip(category.groups.flatMap((group) => group.options), "categoryTooltip"))}</h4>` : ""}
        ${category.groups
        .map((group) => {
        const common = group.options.filter((option) => option.advancedOnly !== true);
        const advanced = group.options.filter((option) => option.advancedOnly === true);
        return `
          <div class="option-row${group.title ? "" : " untitled"}">
            ${group.title ? `<span class="option-row-title">${escapeHTML(group.title)}${renderTooltip(optionTooltip(group.options, "groupTooltip"))}</span>` : ""}
            <div class="option-row-options">
              ${common.length ? `<div class="option-columns">${common.map(checkbox).join("")}</div>` : ""}
              ${advanced.length ? `<div class="option-columns wide">${advanced.map(checkbox).join("")}</div>` : ""}
            </div>
          </div>`;
    })
        .join("")}
      </div>`)
        .join("");
}
/** A group's or category's tooltip: the first one its options give. */
function optionTooltip(options: ControlOption[], key: "groupTooltip" | "categoryTooltip") {
    return options.map((option) => option[key]).find((tooltip) => typeof tooltip === "string" && tooltip !== "");
}
function sameLabel(left: string | undefined, right: string | undefined) {
    const normalize = (value: string | undefined) => (value ?? "").trim().replace(/\s+/g, " ").toLocaleLowerCase();
    return normalize(left) !== "" && normalize(left) === normalize(right);
}
type OptionGroup = { title: string; options: ControlOption[] };
function groupedOptions(options: ControlOption[]) {
    const groups: OptionGroup[] = [];
    for (const option of options) {
        const title = String(option.group ?? "");
        const group = groups.find((candidate) => candidate.title === title);
        if (group) {
            group.options.push(option);
        }
        else {
            groups.push({ title, options: [option] });
        }
    }
    return groups;
}
