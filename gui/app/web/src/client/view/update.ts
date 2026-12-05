import { escapeAttribute, escapeHTML } from "../dom.js";
import { desktopText } from "../desktop-text.js";
import { isUpdateButtonVisible } from "../tauri-updater.js";
import { state } from "../state.js";

export function renderUpdateNavigationItem() {
    if (!isUpdateButtonVisible()) {
        return "";
    }
    const update = state.update;
    const percent = normalizedPercent(update.percent);
    const percentLabel = percent == null ? "" : `${Math.round(percent)}%`;
    const statusClass = escapeAttribute(update.status);
    return `
      <div class="update-nav-anchor" data-update-surface>
        <button class="nav-item update-nav-item ${statusClass}" type="button" data-update-toggle aria-expanded="${update.popoverVisible ? "true" : "false"}" aria-controls="update-popover" aria-haspopup="dialog">
          <span class="nav-icon update-progress-icon" style="--update-progress: ${percent ?? 0}">
            <span class="update-progress-ring" aria-hidden="true"></span>
            <span class="update-progress-symbol" aria-hidden="true">↻</span>
          </span>
          <span class="update-nav-copy">
            <span>${escapeHTML(updateButtonTitle())}</span>
            ${percentLabel && update.status === "downloading" ? `<span>${escapeHTML(percentLabel)}</span>` : ""}
          </span>
        </button>
      </div>
    `;
}

export function renderUpdatePopover() {
    if (!isUpdateButtonVisible() || !state.update.popoverVisible) {
        return "";
    }
    const update = state.update;
    const heading = updatePopoverHeading();
    const summary = updateStatusSummary();
    const message = updateMessage();
    const showVersionList = Boolean(update.availableVersion);
    const versionList = showVersionList
        ? `
        <dl class="update-version-list">
          <div><dt>${escapeHTML(desktopText("update.current"))}</dt><dd>${escapeHTML(update.currentVersion || state.applicationVersion || desktopText("update.unknown"))}</dd></div>
          <div><dt>${escapeHTML(desktopText("update.new"))}</dt><dd>${escapeHTML(update.availableVersion)}</dd></div>
        </dl>`
        : "";
    return `
      <section id="update-popover" class="update-popover" data-update-popover data-update-surface role="dialog" aria-label="${escapeAttribute(heading)}" tabindex="-1">
        <header>
          <strong>${escapeHTML(heading)}</strong>
          ${summary ? `<span>${escapeHTML(summary)}</span>` : ""}
        </header>${versionList}
        ${renderUpdateProgress()}
        ${message ? `<p class="update-message">${escapeHTML(message)}</p>` : ""}
        ${renderUpdateActions()}
      </section>
    `;
}

function renderUpdateActions() {
    const primary = renderUpdateAction();
    if (!primary) return "";
    // Until it is downloading or installing, the update can wait: first-time setup carries on in this version.
    const later = ["available", "downloaded", "error"].includes(state.update.status)
        ? `<button type="button" class="secondary-button" data-update-later>${escapeHTML(desktopText("update.notNow"))}</button>`
        : "";
    return `<div class="update-actions">${later}${primary}</div>`;
}

function renderUpdateProgress() {
    const update = state.update;
    if (!["downloading", "downloaded", "installing"].includes(update.status)) {
        return "";
    }
    const percent = normalizedPercent(update.percent);
    const valueAttribute = percent == null ? "" : ` aria-valuenow="${percent}"`;
    return `
      <div class="update-progress-row" role="progressbar" aria-label="${escapeAttribute(desktopText("update.progress"))}"${valueAttribute}>
        <div class="update-progress-track"><span style="width: ${percent ?? 0}%"></span></div>
        ${percent == null ? "" : `<span>${Math.round(percent)}%</span>`}
      </div>
    `;
}

function renderUpdateAction() {
    switch (state.update.status) {
        case "available":
            if (state.update.rights === "needsAdministrator") return "";
            return `<button type="button" class="update-primary-action" data-update-download>${escapeHTML(desktopText("update.download"))}</button>`;
        case "error":
            if (state.update.failure === "check") {
                return `<button type="button" class="update-primary-action" data-update-retry-check>${escapeHTML(desktopText("update.retryCheck.title"))}</button>`;
            }
            // If download already completed but install failed, offer retry install rather than re-download.
            if (state.update.bytesRid != null) {
                return `<button type="button" class="update-primary-action" data-update-install>${escapeHTML(desktopText("update.retryInstall"))}</button>`;
            }
            return `<button type="button" class="update-primary-action" data-update-download>${escapeHTML(desktopText("update.download"))}</button>`;
        case "downloading":
            return `<button type="button" class="update-primary-action" disabled>${escapeHTML(desktopText("update.downloadingButton"))}</button>`;
        case "downloaded":
            return `<button type="button" class="update-primary-action" data-update-install>${escapeHTML(desktopText("update.install"))}</button>`;
        case "installing":
            return `<button type="button" class="update-primary-action" disabled>${escapeHTML(desktopText("update.startingInstaller"))}</button>`;
        default:
            return "";
    }
}

function updateButtonTitle() {
    switch (state.update.status) {
        case "downloading":
            return desktopText("update.downloadingTitle");
        case "checking":
            return desktopText("update.checkingTitle");
        case "downloaded":
            return desktopText("update.install");
        case "installing":
            return desktopText("update.installingTitle");
        case "error":
            return updateErrorTitle();
        default:
            return desktopText("update.availableTitle");
    }
}

function updatePopoverHeading() {
    switch (state.update.status) {
        case "checking":
            return desktopText("update.checkingTitle");
        case "error":
            return updateErrorTitle();
        default:
            return desktopText("update.availableTitle");
    }
}

function updateErrorTitle() {
    switch (state.update.failure) {
        case "download":
            return desktopText("update.downloadFailed.title");
        case "install":
            return desktopText("update.installFailed");
        default:
            return desktopText("update.checkFailed");
    }
}

function updateStatusSummary() {
    switch (state.update.status) {
        case "downloading":
            return desktopText("update.downloading");
        case "checking":
            return desktopText("update.checking");
        case "downloaded":
            return desktopText("update.ready");
        case "installing":
            return desktopText("update.installerStarting");
        case "error":
            return state.update.failure === "download" ? ""
                : desktopText(state.update.failure === "install" ? "update.installIncomplete" : "update.checkUnavailable");
        default:
            return desktopText("update.versionChange", {
                current: state.update.currentVersion || state.applicationVersion || desktopText("update.current"),
                available: state.update.availableVersion || desktopText("update.newVersion"),
            });
    }
}

function updateMessage() {
    const update = state.update;
    switch (update.status) {
        case "checking": return desktopText("update.checkingMessage");
        case "available":
            if (update.rights === "needsAdministrator") {
                return desktopText("update.needsAdministrator", { version: update.availableVersion });
            }
            return withElevationNote(desktopText("update.availableMessage", { version: update.availableVersion }));
        case "downloading": return desktopText("update.downloadingMessage");
        case "downloaded": return withElevationNote(desktopText("update.downloadedMessage"));
        case "installing": return desktopText("update.installingMessage");
        case "error": {
            if (!update.errorDetail) return "";
            const key = update.failure === "download" ? "update.downloadError"
                : update.failure === "install" ? "update.installError" : "update.checkError";
            return desktopText(key, { error: update.errorDetail });
        }
        default: return "";
    }
}

function withElevationNote(message: string) {
    return state.update.rights === "needsElevation" ? `${message} ${desktopText("update.needsElevation")}` : message;
}

function normalizedPercent(value: unknown) {
    return typeof value === "number" && Number.isFinite(value)
        ? Math.max(0, Math.min(100, value))
        : null;
}
