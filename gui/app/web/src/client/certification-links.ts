import { api } from "./api.js";
import { delegateControls } from "./delegated-controls.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

export function bindCertificationLinks(root: HTMLElement): void {
    delegateControls(root, "click", {
        "a[data-certification-command]": async (link, event) => {
            if (!("__TAURI__" in window)) return;
            event.preventDefault();
            try {
                await api("/api/certification/open", { body: { command: link.dataset.certificationCommand } });
            } catch {
                appendTerminal("error", state.labels.certificationStrings?.openError);
                setTerminalVisible(true);
                scheduleRender();
            }
        },
    });
}
