import { delegateControls } from "./delegated-controls.js";
import { state } from "./state.js";
import { checkForUpdates, dismissUpdatePopover, downloadUpdate, installUpdate, toggleUpdatePopover } from "./tauri-updater.js";

export function bindUpdateEvents(root: HTMLElement) {
    delegateControls(root, "click", {
        "[data-update-toggle]": (_button, event) => {
            event.preventDefault();
            event.stopPropagation();
            const wasVisible = state.update.popoverVisible;
            toggleUpdatePopover(wasVisible ? undefined : () => root.querySelector<HTMLElement>("[data-update-popover]")?.focus());
        },
        "[data-update-download]": async (_button, event) => {
            event.preventDefault();
            event.stopPropagation();
            await downloadUpdate("user");
        },
        "[data-update-install]": async (_button, event) => {
            event.preventDefault();
            event.stopPropagation();
            await installUpdate();
        },
        "[data-update-later]": (_button, event) => {
            event.preventDefault();
            event.stopPropagation();
            dismissUpdatePopover(() => root.querySelector<HTMLElement>("[data-update-toggle]")?.focus());
        },
        "[data-update-retry-check]":(_button, event) => {
            event.stopPropagation();
            void checkForUpdates({ revealOnAvailable: true });
        },
        "[data-update-popover]": (_popover, event) => { event.stopPropagation(); },
    });
    delegateControls(root, "keydown", {
        "[data-update-popover]": (_popover, event) => {
            if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                dismissUpdatePopover(() => root.querySelector<HTMLElement>("[data-update-toggle]")?.focus());
            }
        },
    });
    document.addEventListener("click", (event) => {
        if (event.target instanceof Element && event.target.closest("[data-update-surface]")) return;
        dismissUpdatePopover();
    });
}
