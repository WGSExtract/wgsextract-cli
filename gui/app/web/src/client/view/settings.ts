import { setupRepairMessage } from "./setup.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { allowedFoldersState, ensureAllowedFoldersLoaded } from "../allowed-folders.js";
import { renderIcon, renderIconTitle, renderTooltip } from "../model.js";
import { state } from "../state.js";
import { desktopText } from "../desktop-text.js";
import { canReportSetupProblem } from "../setup-report.js";
import { setupToolSummary } from "./setup-tool-summary.js";
import { renderAppUpdateStepStatus } from "./setup-app-update.js";
import { renderSetupNetworkControls } from "./setup-network.js";
import { renderDisclosureHeader } from "./section-header.js";
import { explicitSectionExpansion } from "../section-expansion.js";
import { configEditorControls, configValueKey, formatDurationMs, formatStorageBytes } from "../../../../shared/rendering.js";
import { ensureStorageSummary } from "../operations.js";
import { useTypesPolicy, type PolicyUseType } from "../../../../shared/policy.js";
import { setupStepsForPlatform } from "../../../../shared/setup-platforms.js";
import { isSetupStepKind, setupStepKindLabelKeys } from "../../../../shared/setup-step-kinds.js";
import type { LocalizedOption, SetupRun, SetupStep, SetupStepResult } from "../../../../shared/types.js";
import { effectiveNetworkMode } from "../../../../shared/network-settings.js";

function renderSettingsStorageBody() {
  const summary = state.storageSummary;
  if (!summary) {
    return `<p class="muted">${escapeHTML(state.loadingStorageSummary ? (state.labels.storageCalculatingLabel ?? "Calculating...") : "—")}</p>`;
  }
  const facts = [
    [state.labels.storageTotalLabel ?? "Total", formatStorageBytes(summary.totalBytes), ""],
    [state.labels.storageAppDataLabel ?? "GUI App Data", formatStorageBytes(summary.appData.bytes), summary.appData.path],
    [state.labels.storageRuntimeLabel ?? "Installed tools", formatStorageBytes(summary.runtime.bytes), summary.runtime.path],
    [state.labels.storageWorkspaceLabel ?? "Users Workspace", formatStorageBytes(summary.workspace.bytes), summary.workspace.path],
  ];
  return `<dl class="library-facts">${facts.map(([label, value, folderPath]) => `<div${folderPath ? ` data-tooltip="${escapeAttribute(folderPath)}"` : ""}><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`).join("")}</dl>`;
}

/** The storage card's button: storage use is calculated only when the user asks, then refreshed the same way. */
function storageSummaryButtonTitle() {
  const strings = state.labels.nextSettingsStrings;
  return state.storageSummary ? strings?.refreshUsage ?? "Refresh disk use" : strings?.checkUsage ?? "Check disk use";
}

/** Updates only the storage summary card and folder size badges in place so focused controls on Settings are never detached. */
export function syncStorageSummaryInDOM() {
  if (typeof document === "undefined") return;
  const body = document.querySelector<HTMLElement>("[data-storage-summary-body]");
  if (body) {
    body.innerHTML = renderSettingsStorageBody();
  }
  const button = document.querySelector<HTMLButtonElement>("[data-storage-summary-check]");
  if (button) {
    button.textContent = storageSummaryButtonTitle();
    button.disabled = state.loadingStorageSummary;
  }
  const wsBadge = document.querySelector<HTMLElement>("[data-workspace-storage-size]");
  if (wsBadge) {
    const bytes = state.storageSummary?.workspace?.bytes;
    if (typeof bytes === "number") {
      wsBadge.textContent = formatStorageBytes(bytes);
      wsBadge.hidden = false;
    } else {
      wsBadge.textContent = "";
      wsBadge.hidden = true;
    }
  }
  for (const badge of document.querySelectorAll<HTMLElement>("[data-folder-storage-size]")) {
    const key = badge.dataset.folderStorageSize ?? "";
    const usage = key ? state.storageSummary?.folders?.[key] : undefined;
    if (usage) {
      badge.textContent = formatStorageBytes(usage.bytes);
      badge.setAttribute("data-tooltip", usage.path);
      badge.hidden = false;
    } else {
      badge.textContent = "";
      badge.removeAttribute("data-tooltip");
      badge.hidden = true;
    }
  }
}

export function renderAllowedFoldersSection() {
  ensureAllowedFoldersLoaded();
  const af = allowedFoldersState();
  const title = desktopText("desktop.allowedFolders.title");
  const help = desktopText("desktop.allowedFolders.help");
  const addLabel = desktopText("desktop.allowedFolders.add");
  const removeLabel = desktopText("desktop.allowedFolders.remove");
  const applyLabel = desktopText("desktop.allowedFolders.apply");
  let body: string;
  if (af.loading && !af.loaded) {
    body = `<p class="muted">${escapeHTML(desktopText("desktop.allowedFolders.loading"))}</p>`;
  } else if (!af.allowedRoots.length) {
    body = `<p class="muted">${escapeHTML(desktopText("desktop.allowedFolders.empty"))}</p>`;
  } else {
    body = `<ul class="allowed-folders-list" style="list-style:none;padding:0;margin:8px 0 0;display:flex;flex-direction:column;gap:6px;">${af.allowedRoots
      .map((folder, index) => {
        const label = af.allowedRootLabels[index] || folder;
        return `<li style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:6px 10px;border:1px solid var(--border,#d8dee6);border-radius:6px;">
          <span title="${escapeAttribute(folder)}" style="word-break:break-all;font-family:var(--mono,monospace);font-size:12px;">${escapeHTML(label)}</span>
          <button type="button" class="action-button secondary" data-allow-folder-remove="${escapeAttribute(folder)}"${af.busy ? " disabled" : ""}>${escapeHTML(removeLabel)}</button>
        </li>`;
      })
      .join("")}</ul>`;
  }
  const restartNote = af.rootsRestartRequired
    ? `<p class="muted" style="margin-top:8px;">${escapeHTML(desktopText("desktop.allowedFolders.restartNote"))} <button type="button" class="action-button primary" data-allow-folder-apply${af.busy ? " disabled" : ""}>${escapeHTML(applyLabel)}</button></p>`
    : "";
  const errorLine = af.error
    ? `<p class="error-text" style="margin-top:8px;">${escapeHTML(af.error)}</p>`
    : "";
  const accessOnlyLabel = desktopText("desktop.allowedFolders.accessOnly");
  const accessOnlyRow = `<label style="display:flex;align-items:center;gap:8px;margin:8px 0 4px;font-size:13px;"><input type="checkbox" checked disabled><span>${escapeHTML(accessOnlyLabel)}</span></label>`;
  return `
    <section class="card allowed-folders-card">
      <div class="setup-status-header">
        <div>
          <h3>${renderIconTitle(title, "folder", undefined, "📁")}</h3>
          <p class="muted">${escapeHTML(help)}</p>
        </div>
        <div class="setup-actions">
          <button type="button" class="action-button primary" data-allow-folder-add${af.busy ? " disabled" : ""}>${renderIcon("folder", undefined, "📁")}${escapeHTML(addLabel)}</button>
        </div>
      </div>
      ${accessOnlyRow}
      ${body}
      ${restartNote}
      ${errorLine}
      ${renderSetupNetworkControls()}
    </section>
  `;
}

export function renderSettingsStorageSection() {
  if (state.storageSummaryRequested) {
    ensureStorageSummary(storageSummaryCacheKey(), syncStorageSummaryInDOM);
  }
  const title = state.labels.storageSummaryTitle ?? "Storage Used";
  return `
    <section class="card storage-summary-card">
      <div class="setup-status-header">
        <div><h3>${renderIconTitle(title, "internaldrive", undefined, "💽")}</h3></div>
        <div class="setup-actions">
          <button type="button" class="action-button secondary" data-storage-summary-check${state.loadingStorageSummary ? " disabled" : ""}>${escapeHTML(storageSummaryButtonTitle())}</button>
        </div>
      </div>
      <div data-storage-summary-body>${renderSettingsStorageBody()}</div>
    </section>
  `;
}

function storageSummaryCacheKey(): string {
  const entries: [string, string][] = [];
  for (const control of configEditorControls(state.manifest ?? {})) {
    for (const setting of control.settings ?? []) {
      if (setting.kind === "path" && setting.moveContents === true) {
        const key = setting.key ?? setting.id;
        const value = String(state.configValues[configValueKey(control, setting)] ?? setting.value ?? "").trim();
        if (key && value) {
          entries.push([key, value]);
        }
      }
    }
  }
  entries.sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify([state.usersWorkspacePath, entries]);
}

export function isSetupSectionCollapsible() {
  const steps = setupStepsForPlatform(state.manifest?.setup?.steps ?? []);
  return steps.length > 0 && state.setupRun?.status !== "running";
}

export function isSetupSectionExpanded() {
  const steps = setupStepsForPlatform(state.manifest?.setup?.steps ?? []);
  const setupRun = state.setupRun ?? {};
  const isRunning = setupRun.status === "running";
  const hasRun = setupRun.status === "ok" || setupRun.status === "warning";
  return steps.length > 0 && (isRunning || (state.setupExpanded ?? !hasRun));
}

export function renderSetupStatusSection() {
  const steps = setupStepsForPlatform(state.manifest?.setup?.steps ?? []);
  const setupRun = state.setupRun ?? {};
  const resultsByID = new Map((setupRun.results ?? []).map((result) => [result.id, result]));
  const hasSteps = steps.length > 0;
  const toolSummary = hasSteps ? setupHeaderToolSummary(steps) : "";
  const isRunning = setupRun.status === "running";
  const hasRun = setupRun.status === "ok" || setupRun.status === "warning";
  const runButtonTitle = hasRun
    ? state.labels.setupRerunButtonTitle ?? "Rerun Setup"
    : state.labels.setupRunButtonTitle ?? "Run Setup";
  // The steps start hidden once setup has run, and show while it runs, before it has run or after it failed.
  const expanded = isSetupSectionExpanded();
  const toggleVerb = expanded ? state.labels.sectionCollapseLabel ?? "Collapse Section" : state.labels.sectionExpandLabel ?? "Expand Section";
  const toggleTitle = escapeAttribute(toggleVerb);
  const toggleName = escapeAttribute(`${toggleVerb}: ${state.labels.setupTitle ?? "Setup"}`);
  const toggle = hasSteps && !isRunning
    ? `<button type="button" class="section-toggle" data-setup-toggle aria-expanded="${expanded}" title="${toggleTitle}" aria-label="${toggleName}">${expanded ? renderIcon("chevron.up", undefined, "⌃") : renderIcon("chevron.down", undefined, "⌄")}</button>`
    : "";
  const failureDetail = setupFailureDetail(setupRun);
  return `
    <section class="card setup-status-card${expanded ? "" : " collapsed"}">
      <div class="setup-status-header">
        <div>
          <h3>${escapeHTML(state.labels.setupTitle ?? "Setup")}</h3>
          <p class="muted">${escapeHTML(hasSteps ? (setupRepairMessage() || setupStatusSummary(setupRun)) : state.labels.setupNoStepsTitle ?? "No setup steps are needed.")}</p>
          ${failureDetail ? `<p class="setup-status-error" role="alert">${escapeHTML(failureDetail)}</p>` : ""}
          ${toolSummary ? `<p class="setup-header-tool">${escapeHTML(toolSummary)}</p>` : ""}
        </div>
        <div class="setup-actions">
          <button type="button" class="action-button secondary" data-open-bundle-workspace title="${escapeAttribute(state.labels.openBundleWorkspaceTooltip ?? "")}">${renderIcon("folder", undefined, "📁")}${escapeHTML(state.labels.openBundleWorkspaceTitle ?? "Open App Data Folder")}</button>
        ${hasSteps
          ? `<button type="button" class="action-button primary" data-run-setup ${isRunning || effectiveNetworkMode(state.networkSettings) === "off" ? "disabled" : ""}>${isRunning ? `<span class="mini-spinner" aria-hidden="true"></span>` : renderIcon("play.fill", undefined, "▶")}${escapeHTML(isRunning ? state.labels.setupRunningTitle ?? "Running setup..." : runButtonTitle)}</button>`
          : ""}
        ${canReportSetupProblem()
          ? `<button type="button" class="action-button secondary" data-report-setup-problem title="${escapeAttribute(desktopText("desktop.setupReport.tooltip"))}">${renderIcon("exclamationmark.triangle", undefined, "⚠️")}${escapeHTML(desktopText("desktop.setupReport.title"))}</button>`
          : ""}
        ${isRunning
          ? `<button type="button" class="action-button secondary" data-cancel-setup>${escapeHTML(state.labels.terminalCancelButtonTitle ?? "Cancel")}</button>`
          : ""}
        ${toggle}
        </div>
      </div>
      ${expanded
        ? `<ol class="setup-step-list">
          ${renderAppUpdateStepStatus()}
          ${steps.map((step) => renderSetupStepStatus(step, resultsByID.get(step.id), setupRun.currentStepID === step.id)).join("")}
        </ol>`
        : ""}
      ${renderSetupIntendedUseControl()}
    </section>
  `;
}

function renderSetupIntendedUseControl() {
  ensureAllowedFoldersLoaded();
  const af = allowedFoldersState();
  const options = useTypesPolicy().ordered_use_types;
  const optionLabels: Record<PolicyUseType, string> = {
    personal: state.labels.useTypePersonal ?? "Personal",
    academic: state.labels.useTypeAcademic ?? "Academic",
    commercial: state.labels.useTypeCommercial ?? "Commercial",
  };
  const label = state.labels.useTypeLabel ?? "Intended use";
  const tooltip = state.labels.useTypeTooltip
    ?? "Some optional third-party programs and reference datasets are licensed only for personal or academic use. This is your own statement, stays on this computer, and takes effect right away.";
  return `
    <div class="controls setup-network-controls" data-use-type-settings>
      <div class="form-row">
        <label class="row-label" for="setup-use-type-picker">${escapeHTML(label)}${renderTooltip(tooltip)}</label>
        <select id="setup-use-type-picker" data-use-type-picker${af.useTypeSaving ? " disabled" : ""}>
          ${options.map((option) => `<option value="${option}" ${af.useType === option ? "selected" : ""}>${escapeHTML(optionLabels[option])}</option>`).join("")}
        </select>
      </div>
      <p class="inline-error" data-use-type-error role="alert"${af.useTypeError ? "" : " hidden"}>${escapeHTML(af.useTypeError)}</p>
    </div>`;
}

function renderSetupStepStatus(step: SetupStep, result: SetupStepResult | undefined, isRunning: boolean) {
  const status = isRunning ? "running" : result?.status ?? "pending";
  const statusLabel = setupStatusLabel(status);
  const duration = formatDurationMs(isRunning ? state.setupRun?.currentStepElapsedMs : result?.durationMs);
  return `
    <li class="setup-step ${escapeAttribute(status)}">
      <span class="setup-step-status" aria-hidden="true">${setupStatusGlyph(status)}</span>
      <span class="setup-step-main">
        <span class="setup-step-title">${escapeHTML(step.label)}</span>
      </span>
      <span class="setup-step-kind">${escapeHTML(setupStepKindLabel(step.kind))}</span>
      <span class="setup-step-duration">${escapeHTML(duration)}</span>
      <span class="setup-step-label">${escapeHTML(statusLabel)}</span>
    </li>
  `;
}

/** What kind of step this is, in words, never its manifest id. */
function setupStepKindLabel(kind: string) {
  return isSetupStepKind(kind) ? state.labels[setupStepKindLabelKeys[kind]] ?? "" : "";
}

function setupHeaderToolSummary(steps: SetupStep[]) {
  const summaries = steps.map((step) => setupToolSummary(step, state.labels)).filter(Boolean);
  return [...new Set(summaries)].join("; ");
}

function setupFailureDetail(setupRun: SetupRun) {
  if (setupRun.status !== "failed") {
    return "";
  }
  return typeof setupRun.error === "string" ? setupRun.error.trim() : "";
}

function setupStatusSummary(setupRun: SetupRun) {
  switch (setupRun.status) {
    case "running":
      return state.labels.setupRunningTitle ?? "Running setup...";
    case "ok":
    case "warning":
      return state.labels.setupStatusOkTitle ?? "Setup completed successfully.";
    case "failed":
      return state.labels.setupStatusFailedTitle ?? "Setup failed. Review command output for details.";
    default:
      return state.labels.setupStatusReadyTitle ?? "Review and run the setup steps.";
  }
}

function setupStatusLabel(status: string) {
  switch (status) {
    case "running":
      return state.labels.setupStepRunningTitle ?? "Running";
    case "ok":
      return state.labels.setupStepOkTitle ?? "OK";
    case "warning":
      return state.labels.setupStepWarningTitle ?? "Warning";
    case "failed":
      return state.labels.setupStepFailedTitle ?? "Failed";
    default:
      return state.labels.setupStepPendingTitle ?? "Pending";
  }
}

function setupStatusGlyph(status: string) {
  switch (status) {
    case "running":
      return `<span class="mini-spinner" aria-hidden="true"></span>`;
    case "ok":
      return "✓";
    case "warning":
      return "!";
    case "failed":
      return "×";
    default:
      return "○";
  }
}

/** Standard UI Options starts collapsed; the key, once toggled, holds it open like a bundle section's. */
const standardOptionsToggleKey = "settings/standard-ui-options";

export function isStandardOptionsExpanded() {
  return explicitSectionExpansion(standardOptionsToggleKey) === true;
}

export function renderStandardOptionsAccessory() {
  const expanded = isStandardOptionsExpanded();
  const title = state.labels.standardOptionsSectionTitle ?? "";
  const header = renderDisclosureHeader("standard-options-title", renderIconTitle(title, "slider.horizontal.3", undefined, "⚙️"), "standard-options-body", standardOptionsToggleKey, expanded);
  return `
    <section class="card standard-options-card${expanded ? "" : " collapsed"}" aria-labelledby="standard-options-title">
      ${header}
      <div id="standard-options-body"${expanded ? "" : " hidden"}>${expanded ? renderStandardOptionsControls() : ""}</div>
    </section>
  `;
}

function renderStandardOptionsControls() {
  const currentOption = state.localizationOptions.find((option) => option.code === state.localizationCode);
  const currentName = currentOption ? languageOptionLabel(currentOption) : state.localizationCode;
  const systemLabel = currentName
    ? `${state.labels.languageSystemDefaultLabel ?? "Use system default"} — ${currentName}`
    : state.labels.languageSystemDefaultLabel ?? "Use system default";
  return `
      <div class="controls">
        ${state.uiPreference
          ? `<label class="form-row">
                <span class="row-label">${escapeHTML(state.labels.nextUIPreferenceLabel)}</span>
                <select data-ui-preference${state.savingUIPreference ? " disabled" : ""}>
                  <option value="classic" ${state.uiPreference === "classic" ? "selected" : ""}>${escapeHTML(state.labels.nextUIClassicLabel)}</option>
                  <option value="next" ${state.uiPreference === "next" ? "selected" : ""}>${escapeHTML(state.labels.nextUIPreviewLabel)}</option>
                </select>
             </label>`
          : ""}
        ${state.localizationOptions.length > 1
          ? `<label class="form-row">
                <span class="row-label">${escapeHTML(state.labels.languagePickerLabel)}</span>
                <select data-locale-picker aria-label="${escapeAttribute(state.labels.languagePickerLabel)}">
                  <option value="__system__" ${state.usingSystemDefaultLocale ? "selected" : ""}>${escapeHTML(systemLabel)}</option>
                  ${state.localizationOptions
              .map((option) => `<option value="${escapeAttribute(option.code)}" ${!state.usingSystemDefaultLocale && option.code === state.localizationCode ? "selected" : ""}>${escapeHTML(languageOptionLabel(option))}</option>`)
              .join("")}
                </select>
              </label>`
          : ""}
        <label class="form-row">
          <span class="row-label">${escapeHTML(state.labels.iconSetPickerLabel)}</span>
          <select data-icon-set-picker aria-label="${escapeAttribute(state.labels.iconSetPickerLabel)}">
            <option value="emoji" ${state.iconSet === "emoji" ? "selected" : ""}>${escapeHTML(state.labels.iconSetEmojiLabel)}</option>
            <option value="platform" ${state.iconSet === "platform" ? "selected" : ""}>${escapeHTML(state.labels.iconSetBootstrapIconsLabel)}</option>
          </select>
        </label>
        <label class="form-row">
          <span class="row-label">${escapeHTML(state.labels.colorThemePickerLabel)}</span>
          <select data-color-theme-picker aria-label="${escapeAttribute(state.labels.colorThemePickerLabel)}">
            <option value="system" ${state.colorTheme === "system" ? "selected" : ""}>${escapeHTML(state.labels.colorThemeSystemLabel)}</option>
            <option value="light" ${state.colorTheme === "light" ? "selected" : ""}>${escapeHTML(state.labels.colorThemeLightLabel)}</option>
            <option value="dark" ${state.colorTheme === "dark" ? "selected" : ""}>${escapeHTML(state.labels.colorThemeDarkLabel)}</option>
          </select>
        </label>
        <label class="form-row">
          <span class="row-label">${escapeHTML(state.labels.webUIFontPickerLabel ?? "Web Font")}</span>
          <select data-web-font-picker aria-label="${escapeAttribute(state.labels.webUIFontPickerLabel ?? "Web Font")}">
            <option value="system" ${state.webUIFont !== "sfPro" ? "selected" : ""}>${escapeHTML(state.labels.webUIFontSystemLabel ?? "Current priority")}</option>
            <option value="sfPro" ${state.webUIFont === "sfPro" ? "selected" : ""}>${escapeHTML(state.labels.webUIFontSFProLabel ?? "SF Pro when available")}</option>
          </select>
        </label>
      </div>`;
}

function languageOptionLabel(option: LocalizedOption) {
  return option.isAITranslated
    ? `${option.displayName} - ${state.labels.languageAITranslatedLabel ?? "AI translated"}`
    : option.displayName;
}
