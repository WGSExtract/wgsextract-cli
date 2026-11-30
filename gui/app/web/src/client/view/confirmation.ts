import type { PendingConfirmation } from "../../../../shared/types.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { desktopText } from "../desktop-text.js";
import { createModalFocusBinder } from "../modal-focus.js";
import { renderIconTitle, resolveText } from "../model.js";
import { scheduleRender } from "../rerender.js";
import { state } from "../state.js";

const bindFocus = createModalFocusBinder("[data-confirm-dialog]", "[data-confirm-input], [data-confirm-cancel]");

export function cancelConfirmation() {
    state.pendingConfirmation = null;
    scheduleRender();
}

export function bindConfirmationFocus(app: HTMLElement) {
    const pending = state.pendingConfirmation;
    bindFocus(app, cancelConfirmation, pending ? { invocation: pending, match: "control" } : undefined);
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
      <section class="confirmation-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title" tabindex="-1" data-confirm-dialog>
        <h2 id="confirm-title">${renderIconTitle(resolveText(confirmation.title ?? action.title, context), action.role === "destructive" ? "exclamationmark.triangle.fill" : action.iconName, action.role === "destructive" ? "⚠️" : action.textIcon, "?")}</h2>
        ${confirmation.message ? `<p>${escapeHTML(resolveText(confirmation.message, context))}</p>` : ""}
        ${requiredText
        ? `<label class="form-row stacked">
                <span>${escapeHTML(confirmation.prompt != null ? resolveText(confirmation.prompt, context) : desktopText("desktop.confirmPrompt", { text: requiredText }))}</span>
                <input type="text" data-confirm-input value="${escapeAttribute(input)}" placeholder="${escapeAttribute(resolveText(requiredText, context))}">
              </label>`
        : ""}
        <div class="modal-actions">
          <button type="button" class="secondary-button" data-confirm-cancel>${escapeHTML(confirmation.cancelButtonTitle ?? desktopText("desktop.cancel"))}</button>
          <button type="button" class="action-button ${action.role === "destructive" ? "danger" : "primary"}" data-confirm-run ${canConfirm ? "" : "disabled"}>${escapeHTML(confirmation.confirmButtonTitle ?? action.title)}</button>
        </div>
      </section>
    </div>
  `;
}
