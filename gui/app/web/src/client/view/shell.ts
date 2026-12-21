import { visiblePages, type UIMode } from "../../../../shared/ui-mode.js";
import type { BundleManifest, BundlePage, LocalizedOption } from "../../../../shared/types.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { desktopText } from "../desktop-text.js";
import { renderIcon, renderTooltip } from "../model.js";
import { state } from "../state.js";
import { renderAppVersion } from "./app-version.js";
import { renderUpdateNavigationItem } from "./update.js";

function requiredManifest(): BundleManifest {
    if (!state.manifest) {
        throw new Error(desktopText("desktop.manifestMissing"));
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
    const topPages = pages.filter((page) => page.sidebarPlacement === "top");
    const primaryPages = pages.filter((page) => page.sidebarPlacement !== "bottom" && page.sidebarPlacement !== "top");
    const bottomPages = pages.filter((page) => page.sidebarPlacement === "bottom");
    const updateItem = renderUpdateNavigationItem();
    const uiSwitch = renderUISwitch();
    const entries = buildPrimaryNavigationEntries(primaryPages);
    if (manifest.id === "wgs-extract") {
        entries.splice(viewerNavigationIndex(manifest.pages, entries), 0, {
            group: viewerNavigationGroup(manifest.pages, entries),
            pageIDs: [],
            html: `
      <button type="button" class="nav-item" data-genome-viewer-open><span class="nav-icon" aria-hidden="true">${renderIcon("genome-viewer", "🔍", "🔍")}</span><span>${escapeHTML(state.labels.viewerTitle ?? "")}</span></button>
      <button type="button" class="nav-item" title="${escapeAttribute(state.labels.geneTitle ?? "")}" data-gene-page-open><span class="nav-icon" aria-hidden="true">${renderIcon("gene-page", "🧬", "🧬")}</span><span>${escapeHTML(state.labels.geneTitle ?? "")}</span></button>`,
        });
    }
    return `
    ${topPages.length ? `<div class="nav-top">${renderNavigationGroups(topPages, false)}</div>` : ""}
    <div class="nav-primary">${renderNavigationEntries(entries)}</div>
    ${bottomPages.length || updateItem || uiSwitch ? `<div class="nav-bottom">${updateItem}${renderNavigationGroups(bottomPages, false)}${uiSwitch}</div>` : ""}
  `;
}

function renderUISwitch() {
    if (state.uiPreference === undefined) return "";
    const { labels, savingUIPreference, uiSwitchError } = state;
    const error = uiSwitchError === "save" ? labels.uiSwitchSaveError
        : uiSwitchError === "busy" ? labels.uiSwitchBusyLabel
        : uiSwitchError === "detach" ? labels.uiSwitchDetachError : undefined;
    return `
      <button type="button" class="nav-item" data-ui-switch title="${escapeAttribute(labels.uiSwitchHelp ?? "")}"${savingUIPreference ? " disabled" : ""}>
        <span class="nav-icon" aria-hidden="true"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 8H3m0 0 4-4M3 8l4 4m-4 4h18m0 0-4-4m4 4-4 4"/></svg></span>
        <span>${escapeHTML(labels.uiSwitchNewLabel ?? "")}</span>
      </button>
      ${error ? `<p class="nav-switch-error" role="alert">${escapeHTML(error)}</p>` : ""}
      ${uiSwitchError === "save" ? `<button type="button" class="nav-item nav-switch-once" data-ui-switch-once>${escapeHTML(labels.uiSwitchOnceLabel ?? "")}</button>` : ""}
    `;
}
type NavigationEntry = { group: string; pageIDs?: string[]; html: string };
/** Collapse pages sharing a `tabGroup` into one sidebar item; switching tabs happens inside the page header. */
function buildPrimaryNavigationEntries(pages: BundlePage[]): NavigationEntry[] {
    const entries: NavigationEntry[] = [];
    const seenGroups = new Set<string>();
    for (const page of pages) {
        const tabGroup = typeof page.tabGroup === "string" && page.tabGroup ? page.tabGroup : "";
        if (!tabGroup) {
            entries.push({ group: String(page.sidebarGroup ?? ""), pageIDs: [page.id], html: renderPageNavigationItem(page) });
            continue;
        }
        if (seenGroups.has(tabGroup)) continue;
        seenGroups.add(tabGroup);
        const members = pages.filter((candidate) => candidate.tabGroup === tabGroup);
        entries.push({
            group: String(page.sidebarGroup ?? ""),
            pageIDs: members.map((member) => member.id),
            html: renderTabGroupNavigationItem(members),
        });
    }
    return entries;
}
function renderTabGroupNavigationItem(members: BundlePage[]) {
    const primary = members[0];
    if (!primary) return "";
    const activeMember = members.find((member) => member.id === state.activePageID);
    const active = Boolean(activeMember);
    const targetID = activeMember?.id ?? primary.id;
    const label = String(primary.tabGroupTitle ?? primary.title);
    const name = primary.sidebarGroup ? ` aria-label="${escapeAttribute(`${primary.sidebarGroup}: ${label}`)}"` : "";
    return `
          <button type="button" class="nav-item${active ? " active" : ""}" data-page-id="${escapeAttribute(targetID)}"${name}${active ? ' aria-current="page"' : ""}>
            <span class="nav-icon" aria-hidden="true">${renderIcon(primary.iconName, primary.textIcon, "◦")}</span>
            <span>${escapeHTML(label)}</span>
          </button>`;
}
/**
 * The built-in Genome Viewer and Gene Page entries go right before the page marked `"viewerNavigationBefore": true`, in its
 * sidebar group, even while that page is hidden (Workflows in Basic), so the group keeps its heading; otherwise last.
 */
function viewerNavigationIndex(allPages: BundlePage[], entries: NavigationEntry[]) {
    const anchor = allPages.findIndex((page) => page.viewerNavigationBefore === true);
    if (anchor < 0) {
        return entries.length;
    }
    return entries.filter((entry) => {
        const firstID = entry.pageIDs?.[0];
        if (!firstID) return false;
        const idx = allPages.findIndex((page) => page.id === firstID);
        return idx >= 0 && idx < anchor;
    }).length;
}
function viewerNavigationGroup(allPages: BundlePage[], entries: NavigationEntry[]) {
    const anchor = allPages.find((page) => page.viewerNavigationBefore === true);
    return anchor ? String(anchor.sidebarGroup ?? "") : entries.at(-1)?.group ?? "";
}
function renderPageNavigationItem(page: BundlePage) {
    const active = page.id === state.activePageID;
    const name = page.sidebarGroup ? ` aria-label="${escapeAttribute(`${page.sidebarGroup}: ${page.title}`)}"` : "";
    return `
          <button type="button" class="nav-item${active ? " active" : ""}" data-page-id="${escapeAttribute(page.id)}"${name}${active ? ' aria-current="page"' : ""}>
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
