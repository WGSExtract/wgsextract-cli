import { api } from "./api.js";
import { delegateControls } from "./delegated-controls.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

export function bindCertificationLinks(root: HTMLElement): void {
    delegateControls(root, "click", {
        "button[data-certification-command]": async (button, event) => {
            if (!event.isTrusted) return;
            const bundle = captureBundleToken();
            try {
                await api("/api/certification/open", { body: { command: button.dataset.certificationCommand } });
            } catch (error) {
                if (!isBundleTokenCurrent(bundle)) return;
                appendTerminal("error", state.labels.certificationStrings?.openError, errorMessage(error));
                setTerminalVisible(true);
                scheduleRender();
            }
        },
    });
}
