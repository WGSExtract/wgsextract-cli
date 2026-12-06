import { api } from "./api.js";
import { bindCertificationLinks } from "./certification-links.js";
import { delegateControls } from "./delegated-controls.js";
import { bindGenomeViewerEvents } from "./genome-viewer-entry.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { openHistoryResultCard, openResultCard } from "./result-card-dialog.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";

export function bindResultEvents(root: HTMLElement) {
    bindGenomeViewerEvents(root);
    bindCertificationLinks(root);
    delegateControls(root, "click", {
        "[data-result-open], [data-result-reveal]": async (button) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            const reveal = button.dataset.resultReveal != null;
            try {
                await api<void>("/api/result/open", {
                    method: "POST",
                    bundleGeneration: bundle.bundleGeneration,
                    body: { path: button.dataset.resultReveal ?? button.dataset.resultOpen, reveal },
                });
            }
            catch (error) {
                if (!isBundleTokenCurrent(bundle)) return;
                appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
                scheduleRender();
            }
        },
        "[data-result-card]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            void openResultCard(button.dataset.resultCard ?? "", state.labels);
        },
        "[data-job-result-card]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            void openHistoryResultCard(button.dataset.jobResultCard ?? "", state.labels);
        },
    });
}
