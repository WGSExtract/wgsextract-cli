import { captureFocus, restoreFocus, type FocusSnapshot } from "./focus-state.js";

/**
 * Keeps keyboard focus in a dialog while it is open: after each render
 * it moves focus into the dialog if a re-render left it behind the dialog, Tab and Shift+Tab
 * cycle through the dialog's controls, and Escape cancels. Once the dialog is gone, focus returns to the control
 * that opened it.
 */
export function createModalFocusBinder(selector: string, primarySelector: string, restoreEdit = true) {
    let opener: FocusSnapshot | null = null;
    let wasOpen = false;
    return function bindModalFocus(app: HTMLElement, cancel: () => void, initialOpener?: FocusSnapshot) {
        const dialog = app.querySelector<HTMLElement>(selector);
        if (!dialog) {
            wasOpen = false;
            if (opener) {
                const snapshot = opener;
                opener = null;
                restoreFocus(app, snapshot);
            }
            return;
        }
        const alreadyFocused = dialog.contains(globalThis.document?.activeElement ?? null);
        if (!wasOpen) {
            wasOpen = true;
            const captured = initialOpener ?? (alreadyFocused ? null : captureFocus(app));
            if (captured) {
                opener = !restoreEdit && "selector" in captured ? { selector: captured.selector } : captured;
            }
        }
        const focusInitial = () => {
            const primary = dialog.querySelector<HTMLElement>(primarySelector) ?? dialog;
            primary.focus({ preventScroll: true });
        };
        if (!alreadyFocused) focusInitial();
        dialog.addEventListener("focusout", ({ target, relatedTarget }) => {
            if (relatedTarget instanceof Element &&
                (dialog.contains(relatedTarget) || relatedTarget.closest('[aria-modal="true"]'))) return;
            // Clicking the backdrop can blur a button without focusing another control.
            queueMicrotask(() => {
                if (!dialog.isConnected || !dialog.ownerDocument.hasFocus()) return;
                const active = dialog.ownerDocument.activeElement;
                if (dialog.contains(active) || active?.closest('[aria-modal="true"]')) return;
                if (target instanceof HTMLElement) target.focus({ preventScroll: true });
                if (!dialog.contains(dialog.ownerDocument.activeElement)) focusInitial();
            });
        });
        dialog.addEventListener("keydown", (event) => {
            if (event.key === "Escape") {
                event.preventDefault();
                cancel();
                return;
            }
            if (event.key !== "Tab") {
                return;
            }
            event.preventDefault();
            const controls = [...dialog.querySelectorAll<HTMLElement>("button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)")];
            const active = controls.findIndex((control) => control === globalThis.document?.activeElement);
            const next = event.shiftKey
                ? (active <= 0 ? controls.length - 1 : active - 1)
                : (active + 1) % controls.length;
            controls[next]?.focus();
        });
    };
}
