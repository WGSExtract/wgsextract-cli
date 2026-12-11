import { diagnosticDocUrl } from "../../../shared/docs-links.js";
import { lineageLinkUrl } from "../../../shared/lineage-links.js";
import { api } from "./api.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

export function bindDiagnosticDocLinks(root: HTMLElement | Document): void {
    const doc = "defaultView" in root ? root : root.ownerDocument;
    const view = doc.defaultView;
    if (!view) return;
    const openLink = async (event: Event) => {
        if (!(event instanceof view.MouseEvent)) return;
        if (event.type === "auxclick" && event.button !== 1) return;
        const link = event.target instanceof view.Element
            ? event.target.closest("button[data-diagnostic-doc], button[data-lineage-link]")
            : null;
        if (!link || !root.contains(link) || link.matches(":disabled")) return;
        event.preventDefault();
        const url = link.hasAttribute("data-lineage-link")
            ? lineageLinkUrl(link.getAttribute("data-lineage-link"))
            : diagnosticDocUrl(link.getAttribute("data-diagnostic-doc"));
        if (!event.isTrusted || !url) return;
        const bundle = captureBundleToken();
        try {
            await api("/api/docs/open", { body: { url: url.href } });
        } catch (error) {
            if (!isBundleTokenCurrent(bundle)) return;
            appendTerminal("error", state.labels.resultTroubleshootingOpenError, errorMessage(error));
            setTerminalVisible(true);
            scheduleRender();
        }
    };
    root.addEventListener("click", (event) => void openLink(event));
    root.addEventListener("auxclick", (event) => void openLink(event));
}
