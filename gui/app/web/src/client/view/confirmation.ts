import { escapeAttribute, escapeHTML } from "../dom.js";
import { desktopText } from "../desktop-text.js";
import { createModalFocusBinder } from "../modal-focus.js";
import { renderIconTitle } from "../model.js";
import { captureBundleToken, isBundleTokenCurrent } from "../operations-state.js";
import { scheduleRender } from "../rerender.js";
import { state } from "../state.js";

const bindFocus = createModalFocusBinder("[data-confirm-dialog]", "[data-confirm-input], [data-confirm-cancel]");

export function cancelConfirmation() {
    state.pendingConfirmation = null;
    scheduleRender();
}

export async function confirmPending() {
    const bundle = captureBundleToken();
    const pending = state.pendingConfirmation;
    if (!isBundleTokenCurrent(bundle) || !pending || (pending.requiredText && pending.input !== pending.requiredText)) {
        return;
    }
    cancelConfirmation();
    await pending.onConfirm();
}

export function bindConfirmationFocus(app: HTMLElement) {
    const invocation = state.pendingConfirmation?.invocation;
    bindFocus(app, cancelConfirmation, invocation ? { invocation, match: "control" } : undefined);
}

export function renderConfirmationDialog() {
    const pending = state.pendingConfirmation;
    if (!pending) {
        return "";
    }
    const { title, message, requiredText, prompt, destructive, iconName, textIcon, input } = pending;
    const preview = pending.reportPreview;
    const canConfirm = !requiredText || input === requiredText;
    return `
    <div class="modal-backdrop" role="presentation">
      <section class="confirmation-modal${preview || pending.reportMode ? " report-modal" : ""}" role="dialog" aria-modal="true" aria-labelledby="confirm-title"${message ? ' aria-describedby="confirm-message"' : ""} tabindex="-1" data-confirm-dialog>
        <h2 id="confirm-title">${renderIconTitle(title, destructive ? "exclamationmark.triangle.fill" : iconName, destructive ? "⚠️" : textIcon, "?")}</h2>
        ${message ? `<p id="confirm-message">${escapeHTML(message)}</p>` : ""}
        ${pending.reportMode ? `<fieldset>
          <label><input type="radio" name="report-mode" data-report-mode value="redacted" ${pending.reportMode === "redacted" ? "checked" : ""}>${escapeHTML(desktopText("desktop.report.redacted"))}</label>
          <label><input type="radio" name="report-mode" data-report-mode value="full" ${pending.reportMode === "full" ? "checked" : ""}>${escapeHTML(desktopText("desktop.report.full"))}</label>
        </fieldset>` : ""}
        ${preview?.logStatus === "missing" || preview?.logStatus === "partial"
        ? `<p>${escapeHTML(desktopText(preview.logStatus === "missing" ? "desktop.report.missing" : "desktop.report.partial"))}</p>` : ""}
        ${preview ? `<label>${escapeHTML(desktopText("desktop.report.local"))}
          <textarea readonly data-scroll-key="report-local" spellcheck="false" rows="6">${escapeHTML(preview.local)}</textarea></label>
          ${preview.shortened ? `<p>${escapeHTML(desktopText("desktop.report.shortened"))}</p>` : ""}
          <label>${escapeHTML(desktopText("desktop.report.outgoing"))}
          <textarea readonly data-scroll-key="report-outgoing" spellcheck="false" rows="10">${escapeHTML(preview.fields)}</textarea></label>` : ""}
        ${requiredText
        ? `<label class="form-row stacked">
                <span>${escapeHTML(prompt ?? desktopText("desktop.confirmPrompt", { text: requiredText }))}</span>
                <input type="text" data-confirm-input value="${escapeAttribute(input)}" placeholder="${escapeAttribute(requiredText)}">
              </label>`
        : ""}
        <div class="modal-actions">
          <button type="button" class="secondary-button" data-confirm-cancel>${escapeHTML(pending.cancelButtonTitle ?? desktopText("desktop.cancel"))}</button>
          ${pending.dismissOnly ? "" : `<button type="button" class="action-button ${destructive ? "danger" : "primary"}" data-confirm-run ${canConfirm ? "" : "disabled"}>${escapeHTML(pending.confirmButtonTitle ?? title)}</button>`}
        </div>
      </section>
    </div>
  `;
}
