import { applyDataSourcePayload, conditionMatches, isSectionVisible, withoutDisabledOptions } from "../../../../shared/rendering.js";
import type { ActionSpec, BundlePage, ManifestLocation, PageSection, ValueMap } from "../../../../shared/types.js";
import { visibleActions, visibleControls, visiblePages, visibleSections } from "../../../../shared/ui-mode.js";
import type { ActionInvocations } from "../action-invocations.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { desktopText } from "../desktop-text.js";
import { commandContext, renderIconTitle, renderLoadingBox } from "../model.js";
import { dropDataSourceOfOtherPage, ensureDataSource } from "../operations.js";
import { isSectionCollapsible, isSectionExpanded, sectionExpansionKey } from "../section-expansion.js";
import { state } from "../state.js";
import { isCheckSelectionAction, renderActionRows, renderActions, renderInlineCheckSelectionActions } from "./actions.js";
import { renderCertificationDirectory } from "./certification-directory.js";
import { matrixClaims } from "./checkbox-matrix.js";
import { renderControls } from "./controls.js";
import { pageSetupErrors, renderDataSourceError, reportDataSourceSetupError, type ReportSetupRequired } from "./data-source-error.js";
import { renderDisclosureHeader } from "./section-header.js";
import {
    isSetupSectionCollapsible,
    isSetupSectionExpanded,
    isStandardOptionsExpanded,
    renderAllowedFoldersSection,
    renderSettingsStorageSection,
    renderSetupStatusSection,
    renderStandardOptionsAccessory,
} from "./settings.js";
import { renderSettingFolderMoveDialog, renderWorkspaceLocationRows } from "./workspace-location.js";

export function renderPage(page: BundlePage, invocations: ActionInvocations = new Map()) {
    const setupErrors = pageSetupErrors();
    const shownMissingStatuses = new Set<string>();
    const sections = renderSections(page, invocations, setupErrors.report, shownMissingStatuses);
    const settingsExpandAll = page.id === "settings" ? renderExpandAllButton(page) : "";
    const certification = state.manifest?.id === "wgs-extract"
        ? renderCertificationDirectory(page.id, [...invocations.values()].filter(({ reference }) => reference.pageID === page.id).map(({ action }) => action))
        : "";
    return `
    <article>
      ${renderPageHeader(page)}
      ${page.id === "settings" ? `${renderAllowedFoldersSection()}${renderSettingsStorageSection()}${settingsExpandAll}${renderSetupStatusSection()}${renderStandardOptionsAccessory()}` : ""}
      <div class="sections">
        ${setupErrors.render()}
        ${sections}
      </div>
      ${certification}
      ${renderSettingFolderMoveDialog()}
    </article>
  `;
}
function renderPageHeader(page: BundlePage) {
    const tabs = renderPageTabBar(page);
    return `<header class="page-header">
      <h2>${renderIconTitle(String(page.headerTitle ?? page.title), page.iconName, page.textIcon, "📄")}</h2>
      <p>${escapeHTML(page.summary)}</p>
      ${tabs}
    </header>`;
}
function renderPageTabBar(page: BundlePage) {
    const tabGroup = typeof page.tabGroup === "string" && page.tabGroup ? page.tabGroup : "";
    if (!tabGroup || !state.manifest) return "";
    const peers = visiblePages(state.manifest, state.uiMode).filter((candidate) => candidate.tabGroup === tabGroup);
    if (peers.length < 2) return "";
    const label = String(page.tabGroupTitle ?? tabGroup);
    return `<div class="page-tabs" role="tablist" aria-label="${escapeAttribute(label)}">
      ${peers.map((peer) => {
        const active = peer.id === page.id;
        return `<button type="button" role="tab" class="page-tab${active ? " active" : ""}" aria-selected="${active}" data-page-id="${escapeAttribute(peer.id)}">${escapeHTML(peer.title)}</button>`;
    }).join("")}
    </div>`;
}

/** Before consent, show the structure without invoking data sources or command prechecks. */
export function renderPagePreview(page: BundlePage) {
    const sections = visibleSections(page, state.uiMode).filter((section) => section.title && section.subsection !== true && !section.visibleWhen?.length);
    return `<article inert>${renderPageHeader(page)}
      <div class="sections">${sections.map((section) =>
        `<section class="card"><header class="section-header"><h3>${renderIconTitle(section.title, section.iconName, section.textIcon, "▦")}</h3></header></section>`
    ).join("")}</div></article>`;
}
function renderSections(page: BundlePage, invocations: ActionInvocations, reportSetupRequired: ReportSetupRequired | undefined, shownMissingStatuses: Set<string>): string {
    const sections = visibleSections(page, state.uiMode);
    const rendered: string[] = [];
    for (let index = 0; index < sections.length; index += 1) {
        const section = sections[index];
        if (!section) continue;
        const children: PageSection[] = [];
        if (section.subsection !== true) {
            for (const child of sections.slice(index + 1)) {
                if (child.subsection !== true) break;
                children.push(child);
                index += 1;
            }
        }
        rendered.push(renderSection(section, page, invocations, children, reportSetupRequired, shownMissingStatuses));
        // Dialog sections render their continuing subsections inside the modal body.
        if (!section.dialog) {
            const expanded = isSectionExpanded(page, section);
            for (const child of children) {
                const html = expanded ? renderSection(child, page, invocations, [], reportSetupRequired, shownMissingStatuses) : "";
                rendered.push(html || (isSectionCollapsible(section) ? hiddenSectionBody(child) : ""));
            }
        }
    }
    const expandAll = page.id === "settings" ? "" : renderExpandAllButton(page, sections);
    return `${expandAll}${rendered.join("")}`;
}
function renderExpandAllButton(page: BundlePage, sections = visibleSections(page, state.uiMode)): string {
    const collapsible = sections.filter((section) => !section.dialog && isSectionCollapsible(section));
    if (state.uiMode !== "advanced" || (page.id !== "settings" && collapsible.length === 0)) {
        return "";
    }
    const sectionsExpanded = collapsible.every((section) => isSectionExpanded(page, section));
    const allExpanded = page.id === "settings"
        ? sectionsExpanded && isStandardOptionsExpanded() && (!isSetupSectionCollapsible() || isSetupSectionExpanded())
        : collapsible.length > 0 && sectionsExpanded;
    const toggleLabel = allExpanded
        ? (state.labels.sectionCollapseAllLabel || "Collapse all")
        : state.labels.sectionExpandAllLabel;
    return `<div><button type="button" class="secondary-button" data-expand-all-sections data-expand-all-mode="${allExpanded ? "collapse" : "expand"}">${escapeHTML(toggleLabel)}</button></div>`;
}
function sectionBodyID(section: PageSection): string {
    return `section-body-${section.id}`;
}
function hiddenSectionBody(section: PageSection): string {
    return `<div id="${escapeAttribute(sectionBodyID(section))}" hidden></div>`;
}
/** Each section data source's last values, shown while it reloads. */
const lastSectionValues = new Map<string, ValueMap>();
export function renderSection(section: PageSection, page: BundlePage, invocations: ActionInvocations = new Map(), subsections: PageSection[] = [], reportSetupRequired?: ReportSetupRequired, shownMissingStatuses?: Set<string>): string {
    const key = `section:${section.id}`;
    const location: ManifestLocation = { pageID: page.id, sectionID: String(section.id ?? "") };
    // Actions can also consume the options shown in the section's continuing subsections.
    const subsectionControls = subsections.flatMap((child) => visibleControls(child, state.uiMode));
    const expanded = isSectionExpanded(page, section, subsectionControls);
    // A collapsed section's data source waits until it is opened, unless the section's visibility may depend on it.
    // Either way, the section reads nothing another page's data source left under the same section ID.
    if (section.dataSource && (expanded || section.visibleWhen?.length)) {
        ensureDataSource(key, location, commandContext());
    } else if (section.dataSource) {
        dropDataSourceOfOtherPage(key, location);
    }
    const setupErrorReported = section.dataSource && reportDataSourceSetupError(key, reportSetupRequired);
    const lastValuesKey = JSON.stringify([state.bundleRootPath, page.id, section.id]);
    const payloadValues = state.dataSourcePayloads.get(key)?.values;
    if (payloadValues) {
        lastSectionValues.set(lastValuesKey, payloadValues);
    }
    // While the section's data source reloads (after any field change), keep its last values, so an option
    // they enable (2M once its panel is installed) isn't dropped from a command run in the meantime.
    const sectionValues = payloadValues ?? (state.loadingDataSources.has(key) ? lastSectionValues.get(lastValuesKey) : undefined) ?? {};
    // A checkbox option disabled by the section's values (a missing download) is never passed to its actions,
    // judged on the options the controls show, including those their own data sources supply.
    const shownControls = (section.controls ?? []).map((control) => {
        const payload = control.dataSource ? state.dataSourcePayloads.get(`control:${control.id}`) : undefined;
        return payload ? applyDataSourcePayload(control, payload) : control;
    });
    const context = withoutDisabledOptions(commandContext({}, sectionValues), [...shownControls, ...subsectionControls]);
    // Checked after the section's own data source starts, so visibleWhen can read the values it returns.
    if (!isSectionVisible(section, context)) {
        return "";
    }
    if (section.pageLink) {
        return `<section class="card"><button type="button" class="doc-link" data-page-id="${escapeAttribute(section.pageLink)}">${escapeHTML(section.title)}</button></section>`;
    }
    const collapsible = isSectionCollapsible(section);
    const titleID = `section-${section.id}`;
    const bodyID = sectionBodyID(section);
    const title = section.title ? renderIconTitle(section.title, section.iconName, section.textIcon, "▦") : "";
    const header = collapsible
        ? renderDisclosureHeader(titleID, title, [bodyID, ...subsections.map(sectionBodyID)].join(" "), sectionExpansionKey(page, section), expanded, section.subtitle)
        : title || section.subtitle
            ? `<header class="section-header">
              ${title ? `<h3 id="${escapeAttribute(titleID)}">${title}</h3>` : ""}
              ${section.subtitle ? `<p>${escapeHTML(section.subtitle)}</p>` : ""}
            </header>`
            : "";
    const sectionClass = `card${section.subsection === true ? " subsection" : ""}${expanded ? "" : " collapsed"}`;
    const labelledBy = title ? ` aria-labelledby="${escapeAttribute(titleID)}"` : "";
    if (!expanded) return `<section class="${sectionClass}"${labelledBy}>${header}${hiddenSectionBody(section)}</section>`;
    const controls = visibleControls(section, state.uiMode)
        .filter((control) => (control.visibleWhen ?? []).every((condition) => conditionMatches(condition, context)));
    // Actions a checkbox matrix shows in its rows aren't repeated below it.
    const claims = matrixClaims(section.controls ?? []);
    const matrixActions = claims.actions;
    const sectionActions = visibleActions(section.actions, state.uiMode).filter((action) => !matrixActions.has(String(action.id ?? "")));
    const renderedControls = controls.filter((control) => !claims.rows.has(control.id));
    // Actions placed after a shown control, inside a control's header, or in the section header render there; the rest below the controls.
    const shownIDs = new Set(renderedControls.filter((control) => control.kind !== "hidden").map((control) => control.id));
    const placedAt = (action: ActionSpec) => typeof action.afterControl === "string" && shownIDs.has(action.afterControl) ? action.afterControl : undefined;
    const placedInHeader = (action: ActionSpec) => typeof action.inControlHeader === "string" && shownIDs.has(action.inControlHeader) ? action.inControlHeader : undefined;
    const placedInSectionHeader = (action: ActionSpec) => action.inSectionHeader === true;
    const afterControlHtml = new Map<string, string>();
    for (const id of new Set(sectionActions.map(placedAt).filter((id): id is string => id !== undefined))) {
        afterControlHtml.set(id, renderActionRows(sectionActions.filter((action) => placedAt(action) === id), context, location, invocations, shownMissingStatuses));
    }
    const headerActionsHtml = new Map<string, string>();
    for (const id of new Set(sectionActions.map(placedInHeader).filter((id): id is string => id !== undefined))) {
        headerActionsHtml.set(id, renderActions(sectionActions.filter((action) => placedInHeader(action) === id), context, location, true, invocations, undefined, false, true));
    }
    const sectionHeaderActions = sectionActions.filter(placedInSectionHeader);
    const headerButtons = sectionHeaderActions.length
        ? renderActions(sectionHeaderActions, context, location, true, invocations, undefined, false, true)
        : "";
    const sectionHeaderActionsHtml = headerButtons ? `<div class="section-header-actions">${headerButtons}</div>` : "";
    const remainingActions = sectionActions.filter((action) => placedAt(action) === undefined && placedInHeader(action) === undefined && !placedInSectionHeader(action));
    const endsWithInlineGroup = renderedControls.at(-1)?.kind === "checkboxGroup" && renderedControls.at(-1)?.layout === "inline";
    const inlineCheckButtons = endsWithInlineGroup && remainingActions.length > 0 && remainingActions.every(isCheckSelectionAction)
        ? renderInlineCheckSelectionActions(remainingActions, context)
        : "";
    // The users workspace heads the section that edits its settings file.
    const workspaceRows = page.id === "settings" && controls.some((control) => control.kind === "configEditor")
        ? renderWorkspaceLocationRows() : "";
    // Empty header and controls blocks would still add their margins: a blank band above the first row.
    const body = `
      ${controls.length
        ? `<div class="controls">
        ${workspaceRows}
        ${renderControls(controls, context, location, invocations, reportSetupRequired, inlineCheckButtons, afterControlHtml, headerActionsHtml)}
      </div>`
        : ""}
      ${state.loadingDataSources.has(key) ? renderLoadingBox(state.labels.loadingTitle) : ""}
      ${section.dataSource && !setupErrorReported ? renderDataSourceError(key) : ""}
      ${!inlineCheckButtons && remainingActions.length ? renderActionRows(remainingActions, context, location, invocations, shownMissingStatuses) : ""}
    `;
    if (section.dialog) {
        const childHtml = subsections
            .map((child) => renderSection(child, page, invocations, [], reportSetupRequired, shownMissingStatuses))
            .filter(Boolean)
            .join("");
        const widthClass = section.dialog.width === "wide" ? " section-modal-wide" : "";
        return `
      <div class="modal-backdrop section-modal-backdrop" role="presentation" data-section-dialog-backdrop="${escapeAttribute(section.id)}">
        <section class="confirmation-modal section-modal${widthClass}" role="dialog" aria-modal="true"${labelledBy} tabindex="-1" data-section-dialog="${escapeAttribute(section.id)}">
          <header class="section-modal-header">
            <div>
              ${title ? `<h2 id="${escapeAttribute(titleID)}">${title}</h2>` : ""}
              ${section.subtitle ? `<p>${escapeHTML(section.subtitle)}</p>` : ""}
            </div>
            <button type="button" class="secondary-button section-modal-close" data-section-dialog-close="${escapeAttribute(section.id)}" aria-label="${escapeAttribute(desktopText("desktop.cancel"))}">×</button>
          </header>
          <div class="section-modal-body">
            ${body}
            ${childHtml}
          </div>
        </section>
      </div>
    `;
    }
    const headerWithActions = collapsible
        ? `${header}${sectionHeaderActionsHtml}`
        : (title || section.subtitle || sectionHeaderActionsHtml)
            ? `<header class="section-header${sectionHeaderActionsHtml ? " section-header-with-actions" : ""}">
              <div class="section-header-text">
                ${title ? `<h3 id="${escapeAttribute(titleID)}">${title}</h3>` : ""}
                ${section.subtitle ? `<p>${escapeHTML(section.subtitle)}</p>` : ""}
              </div>
              ${sectionHeaderActionsHtml}
            </header>`
            : "";
    return `
    <section class="${sectionClass}"${labelledBy}${collapsible ? "" : ` id="${escapeAttribute(bodyID)}"`}>
      ${headerWithActions}
      ${collapsible ? `<div class="section-body" id="${escapeAttribute(bodyID)}">${body}</div>` : body}
    </section>
  `;
}
