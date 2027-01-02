import { setFieldValues } from "./field-selection.js";
import { createModalFocusBinder } from "./modal-focus.js";
import { cancelPendingAlreadyRun, forceRunPendingAlreadyRun } from "./operations-already-run.js";
import { cancelPendingPrerequisites, continuePendingPrerequisites, installPendingPrerequisites } from "./operations-prerequisites-dialog.js";
import { bindPrerequisitesFocus } from "./prerequisites-focus.js";
import { scheduleRender } from "./rerender.js";
import { bindSplitters } from "./splitters.js";
import { state } from "./state.js";
import { bindTooltipEvents } from "./tooltips.js";
import { bindAlreadyRunFocus } from "./view/already-run.js";
import { cancelConfirmation, confirmPending } from "./view/confirmation.js";
import { bindWorkspaceLocationDialog } from "./workspace-location.js";

export function bindRenderedEvents(app: HTMLElement) {
    bindTooltipEvents();
    bindSplitters(app);
    bindWorkspaceLocationDialog(app);
    app.querySelector("[data-confirm-cancel]")?.addEventListener("click", cancelConfirmation);
    app.querySelector<HTMLInputElement>("[data-confirm-input]")?.addEventListener("input", (event) => {
        const target = event.currentTarget as HTMLInputElement;
        const pending = state.pendingConfirmation;
        if (!pending) {
            return;
        }
        pending.input = target.value;
        const button = app.querySelector<HTMLButtonElement>("[data-confirm-run]");
        if (button) {
            button.disabled = Boolean(pending.requiredText && target.value !== pending.requiredText);
        }
    });
    const pending = state.pendingConfirmation;
    app.querySelectorAll<HTMLInputElement>("[data-report-mode]").forEach((radio) => {
        radio.addEventListener("change", () => {
            if (pending?.reportMode && radio.checked) pending.reportMode = radio.value === "full" ? "full" : "redacted";
        });
    });
    app.querySelector("[data-confirm-run]")?.addEventListener("click", () => {
        if (pending === state.pendingConfirmation) void confirmPending();
    });
    app.querySelector("[data-already-run-cancel]")?.addEventListener("click", cancelPendingAlreadyRun);
    app.querySelector("[data-already-run-force]")?.addEventListener("click", () => void forceRunPendingAlreadyRun());
    bindAlreadyRunFocus(app, cancelPendingAlreadyRun);
    app.querySelector("[data-prerequisites-cancel]")?.addEventListener("click", cancelPendingPrerequisites);
    app.querySelector("[data-prerequisites-continue]")?.addEventListener("click", () => void continuePendingPrerequisites());
    app.querySelector("[data-prerequisites-install]")?.addEventListener("click", () => void installPendingPrerequisites());
    bindPrerequisitesFocus(app, cancelPendingPrerequisites);
    app.querySelector("[data-about-close]")?.addEventListener("click", closeAboutDialog);
    app.querySelector("[data-about-backdrop]")?.addEventListener("click", (event) => {
        if (event.target === event.currentTarget) {
            closeAboutDialog();
        }
    });
    app.querySelector<HTMLElement>("[data-about-dialog]")?.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
            event.preventDefault();
            closeAboutDialog();
        }
    });
    for (const button of app.querySelectorAll<HTMLElement>("[data-section-dialog-close]")) {
        button.addEventListener("click", () => closeSectionDialog(button.dataset.sectionDialogClose));
    }
    for (const backdrop of app.querySelectorAll<HTMLElement>("[data-section-dialog-backdrop]")) {
        backdrop.addEventListener("click", (event) => {
            if (event.target === event.currentTarget) {
                closeSectionDialog(backdrop.dataset.sectionDialogBackdrop);
            }
        });
    }
    const openSectionDialog = app.querySelector<HTMLElement>("[data-section-dialog]");
    bindSectionDialogFocus(app, () => closeSectionDialog(openSectionDialog?.dataset.sectionDialog));
}

const bindSectionDialogFocus = createModalFocusBinder(
    "[data-section-dialog]",
    "input:not(:disabled), select:not(:disabled), button:not(:disabled)",
);

function closeSectionDialog(sectionID: string | undefined) {
    if (!sectionID) return;
    const page = state.manifest?.pages.find((candidate) => candidate.id === state.activePageID);
    const section = page?.sections?.find((candidate) => candidate.id === sectionID);
    const closeFields = section?.dialog?.closeFields;
    if (closeFields && Object.keys(closeFields).length) {
        void setFieldValues(closeFields);
    }
}

function closeAboutDialog() {
    state.aboutDialogVisible = false;
    scheduleRender();
}
