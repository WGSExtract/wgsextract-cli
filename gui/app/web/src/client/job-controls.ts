import type { TerminalEntry } from "../../../shared/types.js";
import { escapeAttribute, escapeHTML } from "./dom.js";
import { errorMessage, formatLabel } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminalOutput, findTerminalEntry } from "./terminal-output.js";

/** Run controllers outlive their log tabs. */
export interface JobControl {
    controller: AbortController;
    stop?: () => void | Promise<void>;
    stopRequested?: boolean;
}

export const runningJobControls = new Map<string, JobControl>();

function stoppableRun(job: TerminalEntry | undefined) {
    const run = job?.kind === "command" ? runningJobControls.get(job.id) : undefined;
    return run?.stop && !run.stopRequested && !run.controller.signal.aborted ? run : undefined;
}

export function renderStopJob(job: TerminalEntry | undefined): string {
    if (!job || !stoppableRun(job)) return "";
    const label = state.labels.jobsStopActionLabel ?? "Stop job…";
    const name = formatLabel(state.labels.jobsStopAccessibleLabel ?? "Stop job: %{title}…", { title: job.title });
    return `<button type="button" class="secondary-button job-stop-button" data-job-stop="${escapeAttribute(job.id)}" aria-label="${escapeAttribute(name)}">${escapeHTML(label)}</button>`;
}

export function requestStopJob(id: string) {
    const job = findTerminalEntry(id);
    const run = stoppableRun(job);
    if (!job || !run || state.pendingConfirmation) return;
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
        onConfirm: async () => {
            // The job may have finished while the confirmation was open.
            if (job.kind !== "command" || runningJobControls.get(id) !== run || run.controller.signal.aborted || run.stopRequested) return;
            run.stopRequested = true;
            try {
                if (run.stop) await run.stop();
                else run.controller.abort(); // It left the queue while the dialog was open.
            }
            catch (error) {
                run.stopRequested = false;
                if (job.kind !== "command" || run.controller.signal.aborted) return;
                const message = state.labels.jobsStopFailedLabel ?? "Could not request a stop.";
                appendTerminalOutput(id, `\n${message} ${errorMessage(error)}\n`);
                scheduleRender();
            }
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
