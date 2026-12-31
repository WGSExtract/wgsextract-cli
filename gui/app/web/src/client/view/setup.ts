import { escapeHTML } from "../dom.js";
import type { FocusSnapshot } from "../focus-state.js";
import { createModalFocusBinder } from "../modal-focus.js";
import { formatLabel, renderIcon } from "../model.js";
import { ensureSetupPreflight, setupInstallSizeGB } from "../operations.js";
import { scheduleRender } from "../rerender.js";
import { state } from "../state.js";
import { setupToolSummary } from "./setup-tool-summary.js";
import { setupStepsForPlatform } from "../../../../shared/setup-platforms.js";

const bindFocus = createModalFocusBinder("[data-setup-prompt-dialog]", "[data-setup-prompt-dismiss]");

export function dismissSetupPrompt() {
    state.setupPromptVisible = false;
    state.setupPromptDismissed = true;
    scheduleRender();
}

export function bindSetupPromptFocus(app: HTMLElement, opener: FocusSnapshot | null) {
    // At startup there is no initiating control; the banner or page setup card offers Setup again.
    bindFocus(app, dismissSetupPrompt, opener ?? { selector: "[data-setup-global-start], [data-open-setup-review], [data-run-setup]" });
}

export function setupNeedsAttention() {
    if (state.cliRuntimeError) return true;
    const status = state.setupRun?.status;
    if (status === "ok" || status === "warning") {
        return false;
    }
    if (!state.setupRun && state.cliRuntimeReady) {
        return false;
    }
    return setupAvailable();
}

export function setupAvailable() {
    return setupSteps().length > 0;
}

export function setupHasNeverRun() {
    return setupSteps().length > 0 && !state.setupRun && !state.cliRuntimeReady;
}

export function setupPageID() {
    return state.manifest?.pages?.find((page) => page.id === "settings")?.id ?? state.manifest?.pages?.[0]?.id ?? "";
}

export function setupPromptMessage() {
    const body = setupPromptBody();
    const toolSummary = setupPromptToolSummary();
    return toolSummary ? `${body}\n\n${toolSummary}` : body;
}
function setupPromptBody() {
    const appName = state.manifest?.displayName?.trim() ||
        state.labels.setupPromptAppNameFallback ||
        "This app";
    return formatLabel(state.labels.setupPromptBodyFormat ||
        "Do you want to run setup? %{app} will probably not work properly without running setup.", { app: appName });
}
function setupPromptToolSummary() {
    return setupSteps().map((step) => setupToolSummary(step, state.labels)).find(Boolean);
}
function setupInitialInstallSizeMessage() {
    const sizeGB = setupInstallSizeGB();
    if (!sizeGB) {
        return "";
    }
    return formatLabel(state.labels.setupInitialInstallSizeFormat ||
        "Initial setup will install about %{size} GB.", { size: formatSetupGB(sizeGB) });
}
function setupDiskSpaceMessage() {
    if (!setupInstallSizeGB()) {
        return "";
    }
    ensureSetupPreflight();
    if (state.loadingSetupPreflight) {
        return state.labels.setupDiskSpaceCheckingTitle ?? "Checking available disk space...";
    }
    if (state.setupPreflightError) {
        return formatLabel(state.labels.setupDiskSpaceCheckFailedFormat ||
            "Could not check available disk space: %{error}", { error: state.setupPreflightError });
    }
    return state.setupPreflight?.message ?? "";
}
function setupDiskSpaceClass() {
    if (state.setupPreflight?.severity === "warning") {
        return " warning";
    }
    if (state.setupPreflightError) {
        return " warning";
    }
    return "";
}
function setupRunDisabled() {
    return state.loadingSetupPreflight || state.setupPreflight?.severity === "warning";
}
function formatSetupGB(value: number) {
    return Number.isInteger(value) ? String(value) : value.toFixed(value >= 10 ? 1 : 2);
}

function setupSteps() {
    return setupStepsForPlatform(state.manifest?.setup?.steps ?? []);
}

export function renderSetupGlobalStatusBar(pageAlreadyPromptsSetup = false) {
    if (pageAlreadyPromptsSetup || !setupNeedsAttention()) {
        return "";
    }
    const isRunning = state.setupRun?.status === "running";
    const title = setupGlobalStatusTitle();
    const message = setupGlobalStatusMessage();
    return `
      <button type="button" class="setup-global-banner" data-setup-global-start>
        <span class="setup-global-icon" aria-hidden="true">${isRunning ? `<span class="mini-spinner"></span>` : "⚠"}</span>
        <span class="setup-global-copy">
          <strong>${escapeHTML(title)}</strong>
          <span>${escapeHTML(message)}</span>
        </span>
        <span class="setup-global-action">${escapeHTML(isRunning ? state.labels.setupRunningTitle ?? "Running setup..." : state.labels.setupRunButtonTitle ?? "Run Setup")}</span>
      </button>
    `;
}

export function renderSetupPromptDialog() {
    if (!state.setupPromptVisible) {
        return "";
    }
    const body = setupPromptBody();
    const toolSummary = setupPromptToolSummary();
    const sizeMessage = setupInitialInstallSizeMessage();
    const diskSpaceMessage = setupDiskSpaceMessage();
    const disabled = setupRunDisabled() ? " disabled" : "";
    return `
      <div class="modal-backdrop" role="presentation">
        <section class="confirmation-modal setup-prompt-modal" role="alertdialog" aria-modal="true" aria-labelledby="setup-prompt-title" tabindex="-1" data-setup-prompt-dialog>
          <h2 id="setup-prompt-title">${escapeHTML(state.labels.setupTitle ?? "Setup")}</h2>
          <p>${escapeHTML(body)}</p>
          ${sizeMessage ? `<p class="setup-prompt-size">${escapeHTML(sizeMessage)}</p>` : ""}
          ${diskSpaceMessage ? `<p class="setup-prompt-disk${setupDiskSpaceClass()}">${escapeHTML(diskSpaceMessage)}</p>` : ""}
          ${toolSummary ? `<p class="setup-prompt-tool">${escapeHTML(toolSummary)}</p>` : ""}
          <div class="modal-actions">
            <button type="button" class="secondary-button" data-setup-prompt-dismiss>${escapeHTML(state.labels.terminalCancelButtonTitle ?? "Cancel")}</button>
            <button type="button" class="action-button primary" data-setup-prompt-run${disabled}>${renderIcon("play.fill", undefined, "▶")}${escapeHTML(state.labels.setupRunButtonTitle ?? "Run Setup")}</button>
          </div>
        </section>
      </div>
    `;
}

function setupGlobalStatusTitle() {
    switch (state.setupRun?.status) {
        case "running":
            return state.labels.setupRunningTitle ?? "Running setup...";
        case "failed":
            return state.labels.setupStatusFailedTitle ?? "Setup failed. Review command output for details.";
        default:
            return state.labels.setupTitle ?? "Setup";
    }
}

export function setupRepairMessage(): string {
    if (state.setupRun?.status === "running" || state.setupRun?.status === "failed") return "";
    return state.cliRuntimeErrorCode === "setup_required"
        ? state.labels.nextSetupStrings?.failed ?? "WGS Extract couldn’t start its bundled programs. Open Setup to check the installation."
        : "";
}

function setupGlobalStatusMessage() {
    const repair = setupRepairMessage();
    if (repair) return repair;
    switch (state.setupRun?.status) {
        case "running":
            return state.labels.setupRunningTitle ?? "Running setup...";
        case "failed": {
            const detail = typeof state.setupRun.error === "string" ? state.setupRun.error.trim() : "";
            return detail || (state.labels.setupStatusFailedTitle ?? "Setup failed. Review command output for details.");
        }
        default:
            return state.labels.setupStatusReadyTitle ?? "Review and run the setup steps.";
    }
}
