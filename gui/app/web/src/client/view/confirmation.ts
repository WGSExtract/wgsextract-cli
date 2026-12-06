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
    const canConfirm = !requiredText || input === requiredText;
    return `
    <div class="modal-backdrop" role="presentation">
      <section class="confirmation-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title"${message ? ' aria-describedby="confirm-message"' : ""} tabindex="-1" data-confirm-dialog>
        <h2 id="confirm-title">${renderIconTitle(title, destructive ? "exclamationmark.triangle.fill" : iconName, destructive ? "⚠️" : textIcon, "?")}</h2>
        ${message ? `<p id="confirm-message">${escapeHTML(message)}</p>` : ""}
        ${requiredText
        ? `<label class="form-row stacked">
                <span>${escapeHTML(prompt ?? desktopText("desktop.confirmPrompt", { text: requiredText }))}</span>
                <input type="text" data-confirm-input value="${escapeAttribute(input)}" placeholder="${escapeAttribute(requiredText)}">
              </label>`
        : ""}
        <div class="modal-actions">
          <button type="button" class="secondary-button" data-confirm-cancel>${escapeHTML(pending.cancelButtonTitle ?? desktopText("desktop.cancel"))}</button>
          <button type="button" class="action-button ${destructive ? "danger" : "primary"}" data-confirm-run ${canConfirm ? "" : "disabled"}>${escapeHTML(pending.confirmButtonTitle ?? title)}</button>
        </div>
      </section>
    </div>
  `;
}
