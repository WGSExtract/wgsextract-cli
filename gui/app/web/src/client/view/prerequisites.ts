import type { MissingPrerequisite } from "../../../../shared/types.js";
import { escapeHTML } from "../dom.js";
import { formatLabel, renderLoadingInline } from "../model.js";
import { state } from "../state.js";

/** What the dialog lists for a missing item, e.g. "hs37d5 reference genome", from the bundle's label for its kind. */
export function prerequisiteDescription(item: MissingPrerequisite): string {
    const label = state.manifest?.prerequisites?.kindLabels?.[item.kind];
    return label ? formatLabel(label, { name: item.name }) : item.name;
}

/** Asks what to do about data an action needs that isn't installed: install it, install it yourself, or cancel. */
export function renderPrerequisitesDialog(): string {
    const pending = state.pendingPrerequisites;
    if (!pending) {
        return state.checkingPrerequisites ? renderCheckingNotice() : "";
    }
    return renderPrerequisitesModal(
        pending.missing,
        pending.stillMissing,
        Boolean(pending.action.allowContinueWithoutPrerequisites)
            && pending.missing.every((item) => item.kind !== "reference" && item.kind !== "tool"),
    );
}

/** Shared modal markup for missing reference data or tools (main actions and the gene page). */
export function renderPrerequisitesModal(
    missing: MissingPrerequisite[],
    stillMissing: boolean,
    allowContinueWithout = false,
): string {
    const labels = state.labels;
    const installable = missing.every((item) => item.installArguments);
    const items = missing.map((item) => `<li>${escapeHTML(prerequisiteDescription(item))}</li>`).join("");
    const note = allowContinueWithout
        ? "Choose Download & Continue to download the missing files first, or Continue to run without them (steps that need missing reference data will be skipped)."
        : labels.prerequisitesManualNote;
    const installTitle = allowContinueWithout ? "Download & Continue" : labels.prerequisitesInstallButtonTitle;
    return `
    <div class="modal-backdrop" role="presentation">
      <section class="confirmation-modal prerequisites-modal" role="alertdialog" aria-modal="true" aria-labelledby="prerequisites-title" tabindex="-1" data-prerequisites-dialog>
        <h2 id="prerequisites-title">${escapeHTML(labels.prerequisitesTitle)}</h2>
        <p>${escapeHTML(labels.prerequisitesMessage)}</p>
        <ul class="prerequisites-list">${items}</ul>
        ${stillMissing ? `<p class="prerequisites-still-missing" role="alert">${escapeHTML(labels.prerequisitesStillMissingMessage)}</p>` : ""}
        <p class="prerequisites-note">${escapeHTML(note)}</p>
        <div class="modal-actions">
          <button type="button" class="secondary-button" data-prerequisites-cancel>${escapeHTML(labels.prerequisitesCancelButtonTitle)}</button>
          <button type="button" class="secondary-button" data-prerequisites-continue>${escapeHTML(labels.prerequisitesContinueButtonTitle)}</button>
          ${installable ? `<button type="button" class="action-button ready" data-prerequisites-install autofocus>${escapeHTML(installTitle)}</button>` : ""}
        </div>
      </section>
    </div>
  `;
}

export function renderCheckingNotice(): string {
    return `<div class="prerequisites-checking" role="status">${renderLoadingInline(state.labels.prerequisitesCheckingTitle)}</div>`;
}
