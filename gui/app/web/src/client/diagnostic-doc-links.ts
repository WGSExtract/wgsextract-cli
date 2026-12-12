import { diagnosticDocUrl } from "../../../shared/docs-links.js";
import { lineageLinkUrl } from "../../../shared/lineage-links.js";
import { api } from "./api.js";
import { escapeHTML } from "./dom.js";
import { errorMessage, formatLabel } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

function transmittedLineageValue(url: URL): string {
    const queryHg = url.searchParams.get("hg");
    if (queryHg) return queryHg;
    const segments = url.pathname.split("/").filter(Boolean);
    const raw = url.hostname === "discover.familytreedna.com" ? segments[1] : segments[1];
    try {
        return raw ? decodeURIComponent(raw) : url.href;
    } catch {
        return raw ?? url.href;
    }
}

async function confirmLineageExternalLink(url: URL): Promise<boolean> {
    const value = transmittedLineageValue(url);
    const title = state.labels.resultLineageLinkConfirmTitle ?? "Open external public tree?";
    const message = formatLabel(
        state.labels.resultLineageLinkConfirmMessage
            ?? "This opens %{host} in your browser and sends the predicted haplogroup or marker %{value} in the URL (%{url}). No other sample data is sent.",
        { host: url.hostname, value, url: url.href },
    );
    const cancelLabel = state.labels.resultLineageLinkConfirmCancel ?? "Cancel";
    const openLabel = state.labels.resultLineageLinkConfirmOpen ?? "Open link";
    const dialog = document.createElement("dialog");
    dialog.className = "network-consent-dialog";
    dialog.dataset.lineageLinkConfirmation = "";
    dialog.setAttribute("aria-labelledby", "lineage-link-confirmation-title");
    dialog.setAttribute("aria-describedby", "lineage-link-confirmation-message");
    dialog.innerHTML = `
      <h2 id="lineage-link-confirmation-title">${escapeHTML(title)}</h2>
      <p id="lineage-link-confirmation-message">${escapeHTML(message)}</p>
      <form class="modal-actions" method="dialog">
        <button class="secondary-button" value="cancel" autofocus>${escapeHTML(cancelLabel)}</button>
        <button class="action-button primary" value="open">${escapeHTML(openLabel)}</button>
      </form>`;
    document.body.append(dialog);
    try {
        dialog.showModal();
        await new Promise<void>((resolve) => dialog.addEventListener("close", () => resolve(), { once: true }));
        return dialog.returnValue === "open";
    } finally {
        dialog.remove();
    }
}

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
        const isLineage = link.hasAttribute("data-lineage-link");
        const url = isLineage
            ? lineageLinkUrl(link.getAttribute("data-lineage-link"))
            : diagnosticDocUrl(link.getAttribute("data-diagnostic-doc"));
        if (!event.isTrusted || !url) return;
        const bundle = captureBundleToken();
        if (isLineage && !(await confirmLineageExternalLink(url))) return;
        if (!isBundleTokenCurrent(bundle)) return;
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
