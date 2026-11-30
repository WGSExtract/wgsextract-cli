import { pathInputAttributes } from "./view/path-input.js";
import { renderStorageAdvisory } from "./view/storage-advisory.js";
import { applyDataSourcePayload, configValueKey, rowMatchesFilter, firstPathValue, hydrateRows, isSectionVisible, optionDisabledReason, rowContext, splitPathList, withoutDisabledOptions, } from "../../../shared/rendering.js";
import { escapeAttribute, escapeHTML } from "./dom.js";
import { buildTagStyle, commandContext, configDataSourceContext, displayOption, localizedStatus, localizedTag, renderIcon, renderIconTitle, renderInlineError, renderLoadingBox, renderLoadingInline, renderTooltip, resolveText, tagStyle, } from "./model.js";
import { ensureDataSource } from "./operations.js";
import { state } from "./state.js";
export { renderActionRows, renderActions, renderPrecheckBanner } from "./view/actions.js";
import { renderActionRows, renderActions } from "./view/actions.js";
export { renderSetupStatusSection, renderStandardOptionsAccessory } from "./view/settings.js";
import { renderSetupStatusSection, renderStandardOptionsAccessory } from "./view/settings.js";
import { renderSettingFolderMoveDialog, renderWorkspaceLocationRows } from "./view/workspace-location.js";
import { renderAppVersion } from "./view/app-version.js";
import { renderDefaultSortButton, renderSortableHeading, sortedRows } from "./view/library-sort.js";
import type { ActionInvocations } from "./action-invocations.js";
export { renderSetupGlobalStatusBar, renderSetupPromptDialog, setupHasNeverRun, setupNeedsAttention, setupPageID, setupPromptMessage, } from "./view/setup.js";
import { renderUpdateNavigationItem } from "./view/update.js";
import { actionTitledForUIMode, basicCommandPrefixes, commandRunBy, isShownInUIMode, visibleActions, visibleControls, visibleOptions, visiblePages, visibleRows, visibleSections, type UIMode } from "../../../shared/ui-mode.js";
import type { BundleManifest, BundlePage, CommandContext, LocalizedOption, ControlOption, ControlSpec, ManifestLocation, PageSection, PendingConfirmation, RowColumnSpec, RowSpec, ConfigSetting, ValueMap } from "../../../shared/types.js";
function requiredManifest(): BundleManifest {
    if (!state.manifest) {
        throw new Error("Bundle manifest is not loaded.");
    }
    return state.manifest;
}
export function renderBundleHeader() {
    const manifest = requiredManifest();
    const iconPath = manifest.iconPath ? `/bundle-file?path=${encodeURIComponent(manifest.iconPath)}` : "";
    const icon = iconPath
        ? `<img class="bundle-icon" src="${iconPath}" alt="">`
        : `<div class="bundle-emoji" aria-hidden="true">${renderIcon(manifest.iconName, manifest.textIcon, "🧰")}</div>`;
    return `
    <header class="bundle-header">
      ${icon}
      <h1>${escapeHTML(manifest.displayName)}${renderTooltip(manifest.summary)}</h1>
      ${renderAppVersion()}
      ${renderNetworkOffBadge()}
    </header>
  `;
}
/** A red badge, shown while Network mode is Off, so the user knows the app makes no network requests. */
function renderNetworkOffBadge() {
    if (state.networkSettings.consent === "pending" || state.networkSettings.mode !== "off") {
        return "";
    }
    const tooltip = state.labels.networkOffBadgeTooltip ?? "";
    return `<p class="network-off-badge" data-network-off-badge role="status" title="${escapeAttribute(tooltip)}">${escapeHTML(state.labels.networkOffBadgeTitle ?? "NETWORK OFF")}</p>`;
}
/** The Basic / Advanced switch at the top of the sidebar: a radio group, so exactly one mode is on. */
export function renderUIModeSwitch() {
    const modes: { mode: UIMode; label: string; tooltip: string }[] = [
        { mode: "basic", label: state.labels.uiModeBasicLabel ?? "Basic", tooltip: state.labels.uiModeBasicTooltip ?? "" },
        { mode: "advanced", label: state.labels.uiModeAdvancedLabel ?? "Advanced", tooltip: state.labels.uiModeAdvancedTooltip ?? "" },
    ];
    return `
    <div class="ui-mode-switch" role="radiogroup" aria-label="${escapeAttribute(state.labels.uiModeLabel ?? "Mode")}">
      ${modes
        .map(({ mode, label, tooltip }) => {
        const active = mode === state.uiMode;
        return `<button type="button" role="radio" class="ui-mode-option ${active ? "active" : ""}" aria-checked="${active}" tabindex="${active ? 0 : -1}"
          data-ui-mode="${mode}" title="${escapeAttribute(tooltip)}">${escapeHTML(label)}</button>`;
    })
        .join("")}
    </div>
  `;
}
export function renderLanguagePicker() {
    return `
    <label class="language-picker">
      <span>${escapeHTML(state.labels.languagePickerLabel)}</span>
      <select data-locale-picker>
        <option value="__system__" ${state.usingSystemDefaultLocale ? "selected" : ""}>${escapeHTML(systemLanguageOptionLabel())}</option>
        ${state.localizationOptions
        .map((option) => `<option value="${escapeAttribute(option.code)}" ${!state.usingSystemDefaultLocale && option.code === state.localizationCode ? "selected" : ""}>${escapeHTML(languageOptionLabel(option))}</option>`)
        .join("")}
      </select>
    </label>
  `;
}
function systemLanguageOptionLabel() {
    const currentOption = state.localizationOptions.find((option) => option.code === state.localizationCode);
    const currentName = currentOption ? languageOptionLabel(currentOption) : state.localizationCode;
    return currentName
        ? `${state.labels.languageSystemDefaultLabel ?? "Use system default"} — ${currentName}`
        : state.labels.languageSystemDefaultLabel ?? "Use system default";
}
function languageOptionLabel(option: LocalizedOption) {
    return option.isAITranslated
        ? `${option.displayName} - ${state.labels.languageAITranslatedLabel ?? "AI translated"}`
        : option.displayName;
}
export function renderNavigation() {
    const manifest = requiredManifest();
    const pages = visiblePages(manifest, state.uiMode);
    const primaryPages = pages.filter((page) => page.sidebarPlacement !== "bottom");
    const bottomPages = pages.filter((page) => page.sidebarPlacement === "bottom");
    const updateItem = renderUpdateNavigationItem();
    const entries: NavigationEntry[] = primaryPages.map((page) => ({ group: String(page.sidebarGroup ?? ""), html: renderPageNavigationItem(page) }));
    if (manifest.id === "wgs-extract") {
        entries.splice(viewerNavigationIndex(manifest.pages, primaryPages), 0, {
            group: viewerNavigationGroup(manifest.pages, entries),
            html: `
      <button type="button" class="nav-item" data-genome-viewer-open><span class="nav-icon" aria-hidden="true">${renderIcon("genome-viewer", "🔍", "🔍")}</span><span>${escapeHTML(state.labels.viewerTitle ?? "")}</span></button>
      <button type="button" class="nav-item" title="${escapeAttribute(state.labels.geneTitle ?? "")}" data-gene-page-open><span class="nav-icon" aria-hidden="true">${renderIcon("gene-page", "🧬", "🧬")}</span><span>${escapeHTML(state.labels.geneTitle ?? "")}</span></button>`,
        });
    }
    return `
    <div class="nav-primary">${renderNavigationEntries(entries)}</div>
    ${bottomPages.length || updateItem ? `<div class="nav-bottom">${updateItem}${renderNavigationGroups(bottomPages, false)}</div>` : ""}
  `;
}
type NavigationEntry = { group: string; html: string };
/**
 * The built-in Genome Viewer and Gene Page entries go right before the page marked `"viewerNavigationBefore": true`, in its
 * sidebar group, even while that page is hidden (Gene Region BED in Basic), so the group keeps its heading; otherwise last.
 */
function viewerNavigationIndex(allPages: BundlePage[], shownPages: BundlePage[]) {
    const anchor = allPages.findIndex((page) => page.viewerNavigationBefore === true);
    if (anchor < 0) {
        return shownPages.length;
    }
    return shownPages.filter((page) => allPages.indexOf(page) < anchor).length;
}
function viewerNavigationGroup(allPages: BundlePage[], entries: NavigationEntry[]) {
    const anchor = allPages.find((page) => page.viewerNavigationBefore === true);
    return anchor ? String(anchor.sidebarGroup ?? "") : entries.at(-1)?.group ?? "";
}
function renderPageNavigationItem(page: BundlePage) {
    return `
          <button class="nav-item ${page.id === state.activePageID ? "active" : ""}" data-page-id="${escapeAttribute(page.id)}">
            <span class="nav-icon" aria-hidden="true">${renderIcon(page.iconName, page.textIcon, "◦")}</span>
            <span>${escapeHTML(page.title)}</span>
          </button>`;
}
/** Consecutive entries of one sidebar group share a heading. */
function renderNavigationEntries(entries: NavigationEntry[], showGroupTitles = true) {
    return entries
        .map((entry, index) => `${showGroupTitles && entry.group && entry.group !== entries[index - 1]?.group ? `
      <h2>${escapeHTML(entry.group)}</h2>` : ""}${entry.html}`)
        .join("");
}
export function renderNavigationGroups(pages: BundlePage[], showGroupTitles = true) {
    return renderNavigationEntries(pages.map((page) => ({ group: String(page.sidebarGroup ?? ""), html: renderPageNavigationItem(page) })), showGroupTitles);
}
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
    const sectionActions = visibleActions(section.actions, state.uiMode);
    const controls = visibleControls(section, state.uiMode);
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
        ${renderControls(controls, context, location, invocations)}
      </div>`
        : ""}
      ${state.loadingDataSources.has(key) ? renderLoadingBox(state.labels.loadingTitle) : ""}
      ${state.dataSourceErrors.has(key)
        ? renderInlineError(state.dataSourceErrors.get(key), `<button type="button" data-retry-source="${escapeAttribute(key)}">${escapeHTML(state.labels.retryButtonTitle)}</button>`)
        : ""}
      ${sectionActions.length ? renderActionRows(sectionActions, context, location, invocations) : ""}
    </section>
  `;
}
/** Consecutive `"layout": "inline"` checkbox groups share one row, each with its options side by side. */
function renderControls(controls: ControlSpec[], context: CommandContext, location: ManifestLocation, invocations: ActionInvocations): string {
    const isInline = (control: ControlSpec) => control.kind === "checkboxGroup" && control.layout === "inline";
    let html = "";
    let row: string[] = [];
    const flush = () => {
        if (row.length) {
            html += `<div class="control-row">${row.join("")}</div>`;
            row = [];
        }
    };
    for (const control of controls) {
        if (isInline(control)) {
            row.push(renderControl(control, context, location, invocations));
            continue;
        }
        flush();
        html += renderControl(control, context, location, invocations);
    }
    flush();
    return html;
}
export function renderControl(control: ControlSpec, sectionContext: CommandContext, sectionLocation: ManifestLocation, invocations: ActionInvocations = new Map()) {
    const key = `control:${control.id}`;
    const location: ManifestLocation = { ...sectionLocation, controlID: control.id };
    let renderedControl = control;
    if (control.dataSource) {
        ensureDataSource(key, location, commandContext());
        const payload = state.dataSourcePayloads.get(key);
        if (payload) {
            renderedControl = applyDataSourcePayload(control, payload);
        }
    }
    const error = state.dataSourceErrors.get(key);
    const loading = state.loadingDataSources.has(key);
    let body = "";
    switch (renderedControl.kind) {
        case "text":
        case "path":
            body = renderTextControl(renderedControl);
            break;
        case "dropdown":
            body = renderDropdownControl(renderedControl);
            break;
        case "toggle":
            body = renderToggleControl(renderedControl);
            break;
        case "checkboxGroup":
            body = renderCheckboxGroup(renderedControl, sectionContext);
            break;
        case "infoGrid":
            body = renderInfoGrid(renderedControl);
            break;
        case "libraryList":
            body = renderLibraryList(renderedControl, sectionContext, location, invocations);
            break;
        case "configEditor":
            body = renderConfigEditor(renderedControl, location);
            break;
        default:
            body = renderInlineError(`Unsupported control kind: ${renderedControl.kind}`);
    }
    return `
    <div class="control">
      ${body}
      ${loading && renderedControl.kind !== "libraryList" ? renderLoadingInline(state.labels.loadingTitle) : ""}
      ${error
        ? renderInlineError(error, `<button type="button" data-retry-source="${escapeAttribute(key)}">${escapeHTML(state.labels.retryButtonTitle)}</button>`)
        : ""}
    </div>
  `;
}
export function renderTextControl(control: ControlSpec) {
    const inputID = `control-${control.id}`;
    const rawValue = state.fieldValues[control.id] ?? control.value ?? "";
    const isMultiPath = control.kind === "path" && control.multiple === true;
    const paths = isMultiPath ? splitPathList(rawValue) : [];
    const primaryValue = isMultiPath ? (paths[0] ?? "") : rawValue;
    const pathDisplay = control.pathDisplay === "absolute" ? {
        resolvedPath: state.dataSourcePayloads.get(`control:${control.pathDisplaySource}`)?.displayPaths?.[control.id],
    } : undefined;
    const valueAttributes = control.kind === "path" ? pathInputAttributes(primaryValue, "", pathDisplay) : `value="${escapeAttribute(rawValue)}"`;
    const input = `<input id="${escapeAttribute(inputID)}" type="text" ${valueAttributes}
        placeholder="${escapeAttribute(control.placeholder ?? "")}" data-field-id="${escapeAttribute(control.id)}">`;
    const showInlineViewer = state.manifest?.id === "wgs-extract"
        && control.id === "vcf_path"
        && state.activePageID !== "vcf"
        && /\.(g\.?vcf|vcf)\.(gz|bgz)$/i.test(String(firstPathValue(rawValue)));
    const multiList = isMultiPath && paths.length > 1
        ? `<ol class="multi-path-list" data-multi-path-list="${escapeAttribute(control.id)}">${paths.map((entry, index) => {
            const name = entry.split(/[\\/]/).pop() ?? entry;
            return `<li class="multi-path-item" title="${escapeAttribute(entry)}"><span class="multi-path-index">${index + 1}.</span><span class="multi-path-name">${escapeHTML(name)}</span>${index === 0 ? `<span class="multi-path-badge">primary</span>` : ""}<button type="button" class="multi-path-remove" data-path-remove="${escapeAttribute(control.id)}:${index}" aria-label="Remove ${escapeAttribute(name)}" title="Remove ${escapeAttribute(name)}">×</button></li>`;
        }).join("")}</ol>`
        : "";
    return `
    <div class="form-row${multiList ? " form-row-stacked" : ""}">
      <label class="row-label" for="${escapeAttribute(inputID)}">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</label>
      ${control.kind === "path"
        ? `<div class="path-control-stack"><span class="input-button-row${isMultiPath ? " input-button-row-multi" : ""}">${input}<button type="button" class="secondary-button" data-path-prompt="${escapeAttribute(control.id)}">${escapeHTML(state.labels.chooseButtonTitle)}</button>${isMultiPath ? `<button type="button" class="secondary-button" data-path-add="${escapeAttribute(control.id)}" title="Add additional files">+</button>` : ""}${showInlineViewer ? `<button type="button" class="secondary-button" data-view-reads="${escapeAttribute(control.id)}">${escapeHTML(state.labels.viewerStrings?.viewReads ?? "")}</button>` : ""}</span>${multiList}</div>`
        : input}
    </div>
  `;
}
export function renderDropdownControl(control: ControlSpec) {
    const value = state.fieldValues[control.id] ?? control.value ?? control.options?.find((option) => option.selected)?.id ?? "";
    const options = visibleOptions(control.options, state.uiMode);
    // A list with nothing in it (no reference genome installed yet) says what to do instead of showing a blank menu.
    const emptyText = options.length === 0 && typeof control.emptyText === "string" ? control.emptyText : "";
    return `
    <label class="form-row">
      <span class="row-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</span>
      <select data-field-id="${escapeAttribute(control.id)}">
        ${emptyText
        ? `<option value="" selected disabled>${escapeHTML(emptyText)}</option>`
        : options
            .map((option) => `<option value="${escapeAttribute(option.id)}" ${option.id === String(value) ? "selected" : ""}>${escapeHTML(displayOption(option))}</option>`)
            .join("")}
      </select>
    </label>
  `;
}
export function renderToggleControl(control: ControlSpec) {
    const checked = (state.fieldValues[control.id] ?? control.value ?? "") === "true";
    return `
    <label class="toggle-row">
      <span class="row-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</span>
      <input type="checkbox" ${checked ? "checked" : ""} data-field-id="${escapeAttribute(control.id)}" data-toggle>
    </label>
  `;
}
export function renderCheckboxGroup(control: ControlSpec, context: CommandContext = commandContext()) {
    const selected = state.checkedOptions[control.id] ?? new Set((control.options ?? []).filter((option) => option.selected).map((option) => option.id));
    const options = visibleOptions(control.options, state.uiMode);
    // A lone checkbox named like its group needs no heading: its own name says it, with the tooltip beside it.
    const onlyOption = control.options?.length === 1 ? control.options[0] : undefined;
    const optionNamesGroup = onlyOption != null && sameLabel(displayOption(onlyOption), control.label);
    const optionSuffix = optionNamesGroup ? renderTooltip(control.tooltip) : "";
    const checkbox = (option: ControlOption) => {
        // A disabled option shows unchecked and says on hover what makes it available.
        const disabled = optionDisabledReason(option, context, state.labels.actionUnavailableTitle);
        return `
              <label${disabled ? ` class="disabled" data-tooltip="${escapeAttribute(disabled)}" tabindex="0"` : ""}>
                <input type="checkbox" data-check-group="${escapeAttribute(control.id)}" value="${escapeAttribute(option.id)}" ${selected.has(option.id) && !disabled ? "checked" : ""}${disabled ? " disabled" : ""}>
                <span>${option.iconName || option.textIcon ? renderIconTitle(displayOption(option), option.iconName, option.textIcon) : escapeHTML(displayOption(option))}${optionSuffix}</span>
              </label>`;
    };
    const body = control.layout === "rows"
        ? renderOptionRows(options, checkbox)
        : control.layout === "inline"
        ? `<div class="option-inline">${options.map(checkbox).join("")}</div>`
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
    </fieldset>
  `;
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
export function renderInfoGrid(control: ControlSpec) {
    return `
    <div>
      <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
      <div class="info-grid">
        ${(control.options ?? []).map((option) => `<div>${escapeHTML(displayOption(option))}</div>`).join("")}
      </div>
    </div>
  `;
}
/** A list's rows for this mode: Basic leaves out rows only Advanced's commands use (`rowCommandsValue`). */
export function modeRows(control: ControlSpec, manifest: BundleManifest | null, mode: UIMode): RowSpec[] {
    const rows = visibleRows(hydrateRows(control), mode);
    const value = typeof control.rowCommandsValue === "string" ? control.rowCommandsValue : "";
    if (mode !== "basic" || !value || !manifest) {
        return rows;
    }
    const prefixes = basicCommandPrefixes(manifest, control);
    return rows.filter((row) => {
        const commands = String(row.values?.[value] ?? "").split(",").map((command) => command.trim()).filter(Boolean);
        return !commands.length || commands.some((command) => commandRunBy(command, prefixes));
    });
}

/** The tag ids the list's "hide" checkbox covers, when it's checked (as it is until the user unchecks it). */
export function hiddenRowTags(control: ControlSpec, checked: boolean | undefined): string[] {
    const hide = control.hideRows as { tags?: unknown; checked?: unknown } | undefined;
    if (!hide || !Array.isArray(hide.tags) || !(checked ?? hide.checked !== false)) {
        return [];
    }
    return hide.tags.map(String);
}

export function renderLibraryList(control: ControlSpec, context: CommandContext, location: ManifestLocation, invocations: ActionInvocations = new Map()) {
    const listed = modeRows(control, state.manifest, state.uiMode);
    const key = `control:${control.id}`;
    const hiddenTags = hiddenRowTags(control, state.libraryHideRows.get(key));
    const hide = control.hideRows as { label?: unknown } | undefined;
    const columns = (control.columns ?? []).filter((column) => isShownInUIMode(column, state.uiMode));
    const sort = state.librarySorts.get(key);
    const rows = sortedRows(listed.filter((row) => !(row.tags ?? []).some((tag) => hiddenTags.includes(String(tag.id ?? "")))), columns, sort);
    if (state.loadingDataSources.has(key) && !state.dataSourcePayloads.has(key)) {
        return `
      <div class="library-list">
        <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
        ${renderLoadingBox(state.labels.loadingTitle)}
      </div>
    `;
    }
    const filter = state.libraryFilters.get(key) ?? "";
    const matches = rows.filter((row) => rowMatchesFilter(rowFilterText(row, columns), filter)).length;
    return `
    <div class="library-list">
      ${renderLibraryFacts(control.facts)}
      <div class="library-list-header">
        <div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>
        ${listed.length
        ? `<input type="search" class="library-filter" data-library-filter="${escapeAttribute(key)}"
              value="${escapeAttribute(filter)}" placeholder="${escapeAttribute(state.labels.libraryFilterLabel)}"
              aria-label="${escapeAttribute(state.labels.libraryFilterLabel)}">
          ${renderDefaultSortButton(key, sort)}`
        : ""}
        ${listed.length && hide && typeof hide.label === "string"
        ? `<label class="library-hide-rows"><input type="checkbox" data-library-hide-rows="${escapeAttribute(key)}" ${hiddenTags.length ? "checked" : ""}> ${escapeHTML(hide.label)}</label>`
        : ""}
      </div>
      ${listed.length
        ? `<p class="empty" role="status" data-library-no-matches="${escapeAttribute(key)}" ${matches ? "hidden" : ""}>${escapeHTML(state.labels.libraryNoMatchesTitle)}</p>`
        : ""}
      ${listed.length
        ? `<div class="table-wrap" data-scroll-key="${escapeAttribute(key)}" tabindex="0" role="region" aria-label="${escapeAttribute(control.label)}"><table>
              <thead><tr>
                ${columns.map((column) => renderSortableHeading(key, column, sort)).join("")}
                ${(control.rowActions ?? []).length ? `<th>${escapeHTML(state.labels.actionsColumnTitle)}</th>` : ""}
              </tr></thead>
              <tbody>
                ${rows
            .map((row) => {
            const contextForRow = rowContext(context, row);
            const filterText = rowFilterText(row, columns);
            return `<tr data-filter-text="${escapeAttribute(filterText)}" ${rowMatchesFilter(filterText, filter) ? "" : "hidden"}>
                      ${columns.map((column) => `<td>${renderRowCell(row, column)}</td>`).join("")}
                      ${(control.rowActions ?? []).length
                ? `<td><div class="row-actions">${renderActions((control.rowActions ?? []).map((action) => actionTitledForUIMode(action, state.uiMode)), contextForRow, location, true, invocations)}</div></td>`
                : ""}
                    </tr>`;
        })
            .join("")}
              </tbody>
            </table></div>`
        : `<p class="empty">${escapeHTML(state.labels.libraryEmptyTitle)}</p>`}
    </div>
  `;
}
/** Facts a list's data source reports about where it ran (the Tools page: the computer), as a label/value list. */
export function renderLibraryFacts(facts: unknown): string {
    const rows = (Array.isArray(facts) ? facts : [])
        .map((fact) => fact as { label?: unknown; value?: unknown })
        .filter((fact) => typeof fact.label === "string" && typeof fact.value === "string" && fact.value);
    if (!rows.length) {
        return "";
    }
    return `<dl class="library-facts">${rows.map((fact) => `<div><dt>${escapeHTML(String(fact.label))}</dt><dd>${escapeHTML(String(fact.value))}</dd></div>`).join("")}</dl>`;
}
/** What a table's keyword filter searches: the row's title, tags, status and shown cells, lower case. */
export function rowFilterText(row: RowSpec, columns: RowColumnSpec[]): string {
    return [
        row.title,
        ...(row.tags ?? []).map((tag) => localizedTag(tag)),
        localizedStatus(row.status),
        ...columns.map((column) => column.id === "status" || column.id === "name" ? "" : row.values?.[column.id]),
    ].map((part) => String(part ?? "")).join(" ").toLowerCase();
}

export function renderConfigEditor(control: ControlSpec, location: ManifestLocation) {
    return `
    <div class="config-editor">
      ${control.configFile
        ? `<label class="form-row">
              <span class="row-label">${escapeHTML(control.label || state.labels.settingsFileLabel)}${renderTooltip(control.tooltip)}</span>
              <span class="input-button-row">
                <input type="text" ${pathInputAttributes(state.configFilePaths[control.id] ?? control.configFile.path, "mono")}
                  data-config-path="${escapeAttribute(control.id)}">
                <button type="button" class="secondary-button" data-load-config="${escapeAttribute(control.id)}">${escapeHTML(state.labels.loadButtonTitle)}</button>
              </span>
            </label>
            <button type="button" class="visually-hidden" data-save-config="${escapeAttribute(control.id)}">${escapeHTML(state.labels.saveButtonTitle)}</button>`
        : `<div class="control-label">${escapeHTML(control.label)}${renderTooltip(control.tooltip)}</div>`}
      ${(control.settings ?? []).filter((setting) => state.uiMode === "advanced" || setting.advancedOnly !== true).map((setting) => renderConfigSetting(control, setting, location)).join("")}
    </div>
  `;
}
export function renderConfigSetting(control: ControlSpec, setting: ConfigSetting, controlLocation: ManifestLocation) {
    const key = `${control.id}.${setting.id}`;
    let options = setting.options ?? [];
    if (setting.dataSource) {
        const context = configDataSourceContext(control);
        ensureDataSource(`setting:${key}`, { ...controlLocation, settingID: setting.id }, context);
        options = state.dataSourcePayloads.get(`setting:${key}`)?.options ?? options;
    }
    const value = state.configValues[configValueKey(control, setting)] ?? setting.value ?? "";
    const common = `data-config-control="${escapeAttribute(control.id)}" data-config-setting="${escapeAttribute(setting.id)}"`;
    if (setting.kind === "dropdown") {
        return `
      <label class="form-row">
        <span class="row-label">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</span>
        <select ${common}>
          ${options
            .map((option) => `<option value="${escapeAttribute(option.id)}" ${option.id === String(value) ? "selected" : ""}>${escapeHTML(displayOption(option))}</option>`)
            .join("")}
        </select>
      </label>
    `;
    }
    if (setting.kind === "toggle") {
        return `
      <label class="toggle-row">
        <span class="row-label">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</span>
        <input type="checkbox" ${value === true || value === "true" ? "checked" : ""} ${common} data-toggle>
      </label>
    `;
    }
    const inputID = `setting-${control.id}-${setting.id}`;
    const advisoryID = `${inputID}-storage-advisory`;
    const advisory = setting.kind === "path" ? renderStorageAdvisory(setting.key ?? setting.id, value, advisoryID) : "";
    return `
    <div class="form-row">
      <label class="row-label" for="${escapeAttribute(inputID)}">${escapeHTML(setting.label)}${renderTooltip(setting.tooltip)}</label>
      ${setting.kind === "path"
        ? `<div><span class="input-button-row"><input id="${escapeAttribute(inputID)}" type="text" ${pathInputAttributes(value)} placeholder="${escapeAttribute(setting.placeholder ?? "")}" ${common}${advisory ? ` aria-describedby="${escapeAttribute(advisoryID)}"` : ""}>
              <button type="button" class="secondary-button" data-config-path-prompt="${escapeAttribute(control.id)}:${escapeAttribute(setting.id)}">${escapeHTML(state.labels.chooseButtonTitle)}</button></span>${advisory}</div>`
        : `<input id="${escapeAttribute(inputID)}" type="text" value="${escapeAttribute(value)}" placeholder="${escapeAttribute(setting.placeholder ?? "")}" ${common}>`}
    </div>
  `;
}

export function renderRowCell(row: RowSpec, column: RowColumnSpec) {
    const value = column.id === "name" ? row.title ?? row.values?.[column.id] ?? row.id : column.id === "status" ? localizedStatus(row.status ?? row.values?.status ?? "") : row.values?.[column.id] ?? "";
    if (column.id === "build" || column.id === "tag") {
        const style = buildTagStyle(value);
        return style ? `<div><span class="pill build ${style}">${escapeHTML(value)}</span></div>` : "<div></div>";
    }
    const tags = column.id === "name"
        ? [
            row.status ? `<span class="pill ${tagStyle(row.status)}">${escapeHTML(localizedStatus(row.status))}</span>` : "",
            ...(row.tags ?? []).map((tag) => `<span class="pill ${escapeAttribute(tag.style ?? "secondary")}">${escapeHTML(localizedTag(tag))}</span>`),
        ].join("")
        : "";
    const tooltip = column.id === "name" ? row.tooltip?.trim() : "";
    const label = tooltip
        ? `<span class="row-name-tooltip" tabindex="0" data-tooltip="${escapeAttribute(tooltip)}">${escapeHTML(value)}</span>`
        : escapeHTML(value);
    return `<div>${label}${tags ? `<div class="pill-row">${tags}</div>` : ""}</div>`;
}

export function renderConfirmationDialog() {
    const pending: PendingConfirmation | null = state.pendingConfirmation;
    if (!pending) {
        return "";
    }
    const { action, context, input = "" } = pending;
    const confirmation = action.confirm;
    if (!confirmation) {
        return "";
    }
    const requiredText = resolveText(confirmation.requiredText ?? "", context);
    const canConfirm = !requiredText || input === requiredText;
    return `
    <div class="modal-backdrop" role="presentation">
      <section class="confirmation-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <h2 id="confirm-title">${renderIconTitle(resolveText(confirmation.title ?? action.title, context), action.role === "destructive" ? "exclamationmark.triangle.fill" : action.iconName, action.role === "destructive" ? "⚠️" : action.textIcon, "?")}</h2>
        ${confirmation.message ? `<p>${escapeHTML(resolveText(confirmation.message, context))}</p>` : ""}
        ${requiredText
        ? `<label class="form-row stacked">
                <span>${escapeHTML(resolveText(confirmation.prompt ?? `Type "${requiredText}" to confirm.`, context))}</span>
                <input type="text" data-confirm-input value="${escapeAttribute(input)}" placeholder="${escapeAttribute(resolveText(requiredText, context))}" autofocus>
              </label>`
        : ""}
        <div class="modal-actions">
          <button type="button" class="secondary-button" data-confirm-cancel>${escapeHTML(confirmation.cancelButtonTitle ?? "Cancel")}</button>
          <button type="button" class="action-button ${action.role === "destructive" ? "danger" : "primary"}" data-confirm-run ${canConfirm ? "" : "disabled"}>${escapeHTML(confirmation.confirmButtonTitle ?? action.title)}</button>
        </div>
      </section>
    </div>
  `;
}
