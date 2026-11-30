import { openGenePage } from "./gene-page.js";
import { firstPathValue } from "../../../shared/rendering.js";
import { openGenomeViewer } from "./genome-viewer-launcher.js";
import { commandContext } from "./model.js";
import { delegateControls } from "./delegated-controls.js";
import { runAction } from "./operations.js";
import { state } from "./state.js";

function viewerActionFor(controlID: string) {
    for (const page of state.manifest?.pages ?? []) {
        for (const section of page.sections ?? []) {
            for (const action of section.actions ?? []) {
                if (action.viewerInput === controlID && action.prerequisiteArguments?.length) {
                    return {
                        action,
                        reference: { pageID: page.id, sectionID: String(section.id ?? ""), actionID: String(action.id ?? "") },
                    };
                }
            }
        }
    }
    return null;
}

export function bindGenomeViewerEvents(root: HTMLElement) {
    delegateControls(root, "click", {
        "[data-gene-page-open]": (button) => { openGenePage(button); },
        "[data-genome-viewer-open]": (button) => openGenomeViewer(state.localizationCode, state.labels, button),
        "[data-view-reads]": (button) => {
            const controlID = button.dataset.viewReads ?? "";
            const matched = viewerActionFor(controlID);
            if (matched && state.manifest?.prerequisites) {
                void runAction(matched.action, commandContext(), matched.reference, { opener: button });
                return;
            }
            openGenomeViewer(state.localizationCode, state.labels, button, firstPathValue(state.fieldValues[controlID]));
        },
        "[data-result-viewer]": (button) => openGenomeViewer(state.localizationCode, state.labels, button, button.dataset.resultViewer ?? "", button.dataset.viewerLocus ?? "", { build: button.dataset.viewerBuild ?? "" }),
    });
}
