import { diagnosticDocUrl } from "../../../shared/docs-links.js";
import { api } from "./api.js";
import { errorMessage } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

/** Covers links rendered later as well as links in the sandboxed result card. */
export function bindDiagnosticDocLinks(root: Document): void {
    const ElementType = root.defaultView?.Element;
    if (!ElementType) return;
    const openLink = async (event: MouseEvent) => {
        if (event.type === "auxclick" && event.button !== 1) return;
        const link = event.target instanceof ElementType ? event.target.closest("button[data-diagnostic-doc]") : null;
        if (!link || event.defaultPrevented) return;
        event.preventDefault();
        const url = diagnosticDocUrl(link.getAttribute("data-diagnostic-doc"));
        if (!event.isTrusted || !url) return;
        try {
            await api("/api/docs/open", { body: { url: url.href } });
        } catch (error) {
            appendTerminal("error", state.labels.resultTroubleshootingOpenError, errorMessage(error));
            setTerminalVisible(true);
            scheduleRender();
        }
    };
    root.addEventListener("click", openLink);
    root.addEventListener("auxclick", openLink);
}
