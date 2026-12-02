import type { TerminalEntry } from "../../../shared/types.js";
import { escapeAttribute, escapeHTML } from "./dom.js";
import { formatLabel } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { findTerminalEntry } from "./terminal-output.js";

/** Run controllers outlive their log tabs. */
export const runningActionControllers = new Map<string, AbortController>();

function stoppableController(job: TerminalEntry | undefined): AbortController | undefined {
    const controller = job?.kind === "command" ? runningActionControllers.get(job.id) : undefined;
    return controller?.signal.aborted ? undefined : controller;
}

export function renderStopJob(job: TerminalEntry | undefined): string {
    if (!job || !stoppableController(job)) return "";
    const label = state.labels.jobsStopActionLabel ?? "Stop job…";
    const name = formatLabel(state.labels.jobsStopAccessibleLabel ?? "Stop job: %{title}…", { title: job.title });
    return `<button type="button" class="secondary-button job-stop-button" data-job-stop="${escapeAttribute(job.id)}" aria-label="${escapeAttribute(name)}">${escapeHTML(label)}</button>`;
}

export function requestStopJob(id: string) {
    const job = findTerminalEntry(id);
    const controller = stoppableController(job);
    if (!job || !controller || state.pendingConfirmation) return;
    const title = job.title;
    const message = job.primaryFile
        ? formatLabel(state.labels.jobsStopFileMessage ?? "Stop “%{title}” for %{file}?", { title, file: job.primaryFile })
        : formatLabel(state.labels.jobsStopMessage ?? "Stop “%{title}”?", { title });
    state.pendingConfirmation = {
        title: state.labels.jobsStopConfirmationTitle ?? "Stop job?",
        message,
        destructive: true,
        confirmButtonTitle: state.labels.jobsStopConfirmLabel ?? "Stop job",
        input: "",
        onConfirm: () => {
            // The job may have finished while the confirmation was open.
            if (stoppableController(job) === controller) controller.abort();
        },
    };
    scheduleRender();
}

export function markJobSubmissionUnknown(job: TerminalEntry, jobID: string | null) {
    job.kind = "unknown";
    job.pendingJobID = jobID;
    const message = state.labels.terminalJobSubmissionUnknown ?? "The server may still be running this job. Check its status before trying again.";
    job.body = [job.body, message, jobID].filter(Boolean).join("\n");
    job.status = {
        severity: "warning",
        symbol: "?",
        title: state.labels.jobsStatusUnknownLabel ?? "Status unknown",
        blurb: message,
        detail: jobID ?? "",
    };
}
