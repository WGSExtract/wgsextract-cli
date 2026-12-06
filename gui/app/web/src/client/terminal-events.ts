import { delegateControls, requiredDataset } from "./delegated-controls.js";
import { requestStopJob } from "./job-controls.js";
import { deleteCheckedJobs, setAllJobsChecked, setJobChecked } from "./jobs-list.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { activeTerminalCopyText, closeTerminalTab, openJob } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

export function bindTerminalEvents(root: HTMLElement) {
    let copyFeedbackTimer = 0;
    delegateControls(root, "click", {
        "[data-terminal-tab]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            state.activeTerminalIndex = Number(button.dataset.terminalTab);
            // A tab in the collapsed row opens the pane to show what it holds.
            setTerminalVisible(true);
            scheduleRender();
        },
        "[data-job-open]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            openJob(requiredDataset(button, "jobOpen"));
            scheduleRender();
        },
        "[data-terminal-tab-close]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            closeTerminalTab(Number(button.dataset.terminalTabClose));
            scheduleRender();
        },
        "[data-job-stop]": (button) => requestStopJob(requiredDataset(button, "jobStop")),
        "input[data-job-check]": (input) => {
            if (!(input instanceof HTMLInputElement) || !isBundleTokenCurrent(captureBundleToken())) return;
            setJobChecked(requiredDataset(input, "jobCheck"), input.checked);
            scheduleRender();
        },
        "input[data-jobs-select-all]": (input) => {
            if (!(input instanceof HTMLInputElement) || !isBundleTokenCurrent(captureBundleToken())) return;
            setAllJobsChecked(input.checked);
            scheduleRender();
        },
        "[data-jobs-delete]": async () => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            await deleteCheckedJobs(bundle);
            if (isBundleTokenCurrent(bundle)) scheduleRender();
        },
        "[data-terminal-copy]": async () => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            await copyText(activeTerminalCopyText());
            if (!isBundleTokenCurrent(bundle)) return;
            state.terminalCopyFeedback = true;
            window.clearTimeout(copyFeedbackTimer);
            copyFeedbackTimer = window.setTimeout(() => {
                state.terminalCopyFeedback = false;
                scheduleRender();
            }, 1600);
            scheduleRender();
        },
        "[data-terminal-toggle]": () => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            setTerminalVisible(!state.isTerminalVisible);
            scheduleRender();
        },
    });
}

async function copyText(text: string) {
    if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        return;
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    textarea.select();
    try {
        document.execCommand("copy");
    }
    finally {
        textarea.remove();
    }
}
