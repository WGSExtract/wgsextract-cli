import { applyDataSourcePayload, isSectionVisible, withoutDisabledOptions } from "../../../../shared/rendering.js";
import type { BundlePage, ControlSpec, ManifestLocation, PageSection, ValueMap } from "../../../../shared/types.js";
import { visibleActions, visibleControls, visibleSections } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { commandContext, renderIcon, renderIconTitle, renderInlineError, renderLoadingBox } from "../model.js";
import { ensureDataSource } from "../operations.js";
import { state } from "../state.js";
import { isCheckSelectionAction, renderActionRows, renderInlineCheckSelectionActions } from "./actions.js";
import { matrixClaims } from "./checkbox-matrix.js";
import { renderControls } from "./controls.js";
import { renderSetupStatusSection, renderStandardOptionsAccessory } from "./settings.js";
import { renderSettingFolderMoveDialog, renderWorkspaceLocationRows } from "./workspace-location.js";

export function renderPage(page: BundlePage, invocations: ActionInvocations = new Map()) {
    return `
    <article>
      <header class="page-header">
        <h2>${renderIconTitle(String(page.headerTitle ?? page.title), page.iconName, page.textIcon, "📄")}</h2>
        <p>${escapeHTML(page.summary)}</p>
      </header>
      ${page.id === "settings" ? `${renderSetupStatusSection()}${renderStandardOptionsAccessory()}` : ""}
      <div class="sections">
        ${renderSections(page, invocations)}
      </div>
      ${renderSettingFolderMoveDialog()}
    </article>
  `;
}
/**
 * Advanced mode shows each titled section collapsed to its header row until it is expanded, except sections marked
 * `"collapsible": false` (the Inputs every other section needs) and `"collapsible": "open"` ones, which start open.
 * Explicitly collapsed sections also collapse in Basic. Collapsed sections hide their continuing subsections.
 */
export function isSectionCollapsible(section: PageSection): boolean {
    return (state.uiMode === "advanced" || section.collapsed === true) && Boolean(section.title) && section.subsection !== true && section.collapsible !== false;
}
export function sectionExpansionKey(page: BundlePage, section: PageSection): string {
    return `${page.id}/${String(section.id ?? "")}`;
}
/** Whether a section shows its body: its default (open for "open" sections), unless the user toggled it. */
export function isSectionExpanded(page: BundlePage, section: PageSection): boolean {
    if (!isSectionCollapsible(section)) {
        return true;
    }
    return (section.collapsible === "open") !== state.toggledSections.has(sectionExpansionKey(page, section));
}
function renderSections(page: BundlePage, invocations: ActionInvocations): string {
    let parentCollapsed = false;
    const sections = visibleSections(page, state.uiMode);
    const rendered = sections
        .map((section, index) => {
            if (section.subsection === true) {
                return parentCollapsed ? "" : renderSection(section, page, invocations);
            }
            parentCollapsed = !isSectionExpanded(page, section);
            const subsectionControls: ControlSpec[] = [];
            for (const child of sections.slice(index + 1)) {
                if (child.subsection !== true) break;
                subsectionControls.push(...visibleControls(child, state.uiMode));
            }
            return renderSection(section, page, invocations, subsectionControls);
        });
    return rendered.join("");
}
function renderSectionToggle(page: BundlePage, section: PageSection, expanded: boolean): string {
    const verb = expanded ? state.labels.sectionCollapseLabel ?? "Collapse Section" : state.labels.sectionExpandLabel ?? "Expand Section";
    // Screen readers list the buttons apart from their headings, so each names its section.
    const name = escapeAttribute(`${verb}: ${String(section.title ?? "")}`);
    const icon = expanded ? renderIcon("chevron.up", undefined, "⌃") : renderIcon("chevron.down", undefined, "⌄");
    return `<button type="button" class="section-toggle" data-section-toggle="${escapeAttribute(sectionExpansionKey(page, section))}" aria-expanded="${expanded}" aria-controls="section-body-${escapeAttribute(section.id)}" title="${escapeAttribute(verb)}" aria-label="${name}">${icon}</button>`;
}
/** Each section data source's last values, shown while it reloads. */
const lastSectionValues = new Map<string, ValueMap>();
export function renderSection(section: PageSection, page: BundlePage, invocations: ActionInvocations = new Map(), subsectionControls: ControlSpec[] = []) {
    const key = `section:${section.id}`;
    const location: ManifestLocation = { pageID: page.id, sectionID: String(section.id ?? "") };
    if (section.dataSource) {
        ensureDataSource(key, location, commandContext());
    }
    const payloadValues = state.dataSourcePayloads.get(key)?.values;
    if (payloadValues) {
        lastSectionValues.set(key, payloadValues);
    }
    // While the section's data source reloads (after any field change), keep its last values, so an option
    // they enable (2M once its panel is installed) isn't dropped from a command run in the meantime.
    const sectionValues = payloadValues ?? (state.loadingDataSources.has(key) ? lastSectionValues.get(key) : undefined) ?? {};
    // A checkbox option disabled by the section's values (a missing download) is never passed to its actions,
    // judged on the options the controls show, including those their own data sources supply.
    const shownControls = (section.controls ?? []).map((control) => {
        const payload = control.dataSource ? state.dataSourcePayloads.get(`control:${control.id}`) : undefined;
        return payload ? applyDataSourcePayload(control, payload) : control;
    });
    // Actions can also consume the options shown in the section's continuing subsections.
    const context = withoutDisabledOptions(commandContext({}, sectionValues), [...shownControls, ...subsectionControls]);
    // Checked after the section's own data source starts, so visibleWhen can read the values it returns.
    if (!isSectionVisible(section, context)) {
        return "";
    }
    const collapsible = isSectionCollapsible(section);
    const expanded = isSectionExpanded(page, section);
    const header = section.title || section.subtitle
        ? `<header class="section-header${collapsible ? " collapsible" : ""}">
        <div class="section-heading">
        ${section.title
            ? `<h3 id="section-${escapeAttribute(section.id)}">${renderIconTitle(section.title, section.iconName, section.textIcon, "▦")}</h3>`
            : ""}
        ${section.subtitle && expanded ? `<p>${escapeHTML(section.subtitle)}</p>` : ""}
        </div>
        ${collapsible ? renderSectionToggle(page, section, expanded) : ""}
      </header>`
        : "";
    const sectionClass = `card${section.subsection === true ? " subsection" : ""}${expanded ? "" : " collapsed"}`;
    if (!expanded) {
        return `
    <section class="${sectionClass}" id="section-body-${escapeAttribute(section.id)}" aria-labelledby="section-${escapeAttribute(section.id)}">
      ${header}
    </section>
  `;
    }
    const controls = visibleControls(section, state.uiMode);
    // Actions a checkbox matrix shows in its rows aren't repeated below it.
    const claims = matrixClaims(section.controls ?? []);
    const matrixActions = claims.actions;
    const sectionActions = visibleActions(section.actions, state.uiMode).filter((action) => !matrixActions.has(String(action.id ?? "")));
    const renderedControls = controls.filter((control) => !claims.rows.has(control.id));
    const endsWithInlineGroup = renderedControls.at(-1)?.kind === "checkboxGroup" && renderedControls.at(-1)?.layout === "inline";
    const inlineCheckButtons = endsWithInlineGroup && sectionActions.length > 0 && sectionActions.every(isCheckSelectionAction)
        ? renderInlineCheckSelectionActions(sectionActions, context)
        : "";
    const remainingActions = inlineCheckButtons ? [] : sectionActions;
    // The users workspace heads the section that edits its settings file.
    const workspaceRows = page.id === "settings" && controls.some((control) => control.kind === "configEditor")
        ? renderWorkspaceLocationRows() : "";
    // Empty header and controls blocks would still add their margins: a blank band above the first row.
    return `
    <section class="${sectionClass}" id="section-body-${escapeAttribute(section.id)}" aria-labelledby="section-${escapeAttribute(section.id)}">
      ${header}
      ${controls.length
        ? `<div class="controls">
        ${workspaceRows}
        ${renderControls(controls, context, location, invocations, inlineCheckButtons)}
      </div>`
        : ""}
      ${state.loadingDataSources.has(key) ? renderLoadingBox(state.labels.loadingTitle) : ""}
      ${state.dataSourceErrors.has(key)
        ? renderInlineError(state.dataSourceErrors.get(key), `<button type="button" data-retry-source="${escapeAttribute(key)}">${escapeHTML(state.labels.retryButtonTitle)}</button>`)
        : ""}
      ${remainingActions.length ? renderActionRows(remainingActions, context, location, invocations) : ""}
    </section>
  `;
}
