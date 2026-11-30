import { resolveText } from "./model.js";
import { runAction } from "./operations-actions.js";
import { cancelPendingAlreadyRun, forceRunPendingAlreadyRun } from "./operations-already-run.js";
import { cancelPendingPrerequisites, continuePendingPrerequisites, installPendingPrerequisites } from "./operations-prerequisites-dialog.js";
import { bindPrerequisitesFocus } from "./prerequisites-focus.js";
import { scheduleRender } from "./rerender.js";
import { bindSplitters } from "./splitters.js";
import { state } from "./state.js";
import { bindTooltipEvents } from "./tooltips.js";
import { bindAlreadyRunFocus } from "./view/already-run.js";
import { bindWorkspaceLocationDialog } from "./workspace-location.js";

export function bindRenderedEvents(app: HTMLElement) {
    bindTooltipEvents();
    bindSplitters(app);
    bindWorkspaceLocationDialog(app);
    app.querySelector("[data-confirm-cancel]")?.addEventListener("click", () => {
        state.pendingConfirmation = null;
        scheduleRender();
    });
    app.querySelector<HTMLInputElement>("[data-confirm-input]")?.addEventListener("input", (event) => {
        const target = event.currentTarget as HTMLInputElement;
        const pending = state.pendingConfirmation;
        if (!pending?.action.confirm) {
            return;
        }
        pending.input = target.value;
        const requiredText = resolveText(pending.action.confirm.requiredText ?? "", pending.context);
        const button = app.querySelector<HTMLButtonElement>("[data-confirm-run]");
        if (button) {
            button.disabled = Boolean(requiredText && target.value !== requiredText);
        }
    });
    app.querySelector("[data-confirm-run]")?.addEventListener("click", async () => {
        const pending = state.pendingConfirmation;
        if (!pending) {
            return;
        }
        state.pendingConfirmation = null;
        const { confirm: _confirm, ...action } = pending.action;
        await runAction(action, pending.context, pending.reference);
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
}

function closeAboutDialog() {
    state.aboutDialogVisible = false;
    scheduleRender();
}
