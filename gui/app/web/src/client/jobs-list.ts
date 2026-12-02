import { escapeAttribute, escapeHTML } from "./dom.js";
import { renderStopJob } from "./job-controls.js";
import { formatLabel } from "./model.js";
import { state } from "./state.js";
import { renderTerminalTabLabel } from "./terminal-tab-label.js";
import type { JobSummary } from "../../../shared/job-history.js";
import type { TerminalEntry } from "../../../shared/types.js";

type JobRow = TerminalEntry | JobSummary;

export function renderJobsList(main: TerminalEntry | undefined): string {
    const labels = state.labels;
    const live = renderJobsTable(state.jobHistory);
    const history = renderJobsTable(state.savedJobHistory, labels.jobsHistoryLabel ?? "Run history");
    const list = live + history || `<p class="jobs-empty">${escapeHTML(labels.jobsEmptyLabel ?? "")}</p>`;
    const messages = main?.body
        ? `<section class="jobs-messages" aria-label="${escapeAttribute(labels.jobsMessagesLabel ?? "Messages")}">
        <h3>${escapeHTML(labels.jobsMessagesLabel ?? "Messages")}</h3>
        <pre>${escapeHTML(main.body)}</pre>
      </section>`
        : "";
    return `<div class="jobs-list">${list}${messages}</div>`;
}

/** Plain text of the Jobs tab, for its Copy button. */
export function jobsListText(main: TerminalEntry | undefined): string {
    const rows = (jobs: JobRow[]) => [...jobs].reverse().map((job) => [job.title, jobStatusLabel(job), formatStartedAt(job.startedAt), job.primaryFile ?? ""].join("\t"));
    const history = state.savedJobHistory.length ? [state.labels.jobsHistoryLabel ?? "Run history", ...rows(state.savedJobHistory)] : [];
    return [...rows(state.jobHistory), ...history, main?.body ?? ""].filter(Boolean).join("\n");
}

function renderJobsTable(jobs: JobRow[], caption?: string): string {
    if (!jobs.length) return "";
    const labels = state.labels;
    return `<table class="jobs-table">
      ${caption ? `<caption class="jobs-history-heading">${escapeHTML(caption)}</caption>` : ""}
      <thead><tr>
        <th scope="col">${escapeHTML(labels.jobsColumnJobLabel ?? "Job")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnStatusLabel ?? "Status")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnStartedLabel ?? "Started")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnFileLabel ?? "File")}</th>
        ${caption ? "" : `<th scope="col">${escapeHTML(labels.jobsColumnActionsLabel ?? "Actions")}</th>`}
      </tr></thead>
      <tbody>${[...jobs].reverse().map(renderJobRow).join("")}</tbody>
    </table>`;
}

function renderJobRow(job: JobRow): string {
    const started = job.startedAt == null ? "" : `<time datetime="${escapeAttribute(new Date(job.startedAt).toISOString())}">${escapeHTML(formatStartedAt(job.startedAt))}</time>`;
    const file = job.primaryFile ?? "";
    const title = renderTerminalTabLabel(job);
    const jobTitle = "body" in job
        ? `<button type="button" class="terminal-tab-wrap jobs-tab ${escapeAttribute(job.kind)}" data-job-open="${escapeAttribute(job.id)}">${title}</button>`
        : `<span class="jobs-history-job">${title}</span>`;
    return `<tr class="jobs-row ${escapeAttribute(job.kind)}">
      <td>${jobTitle}</td>
      <td class="jobs-status">${renderJobStatus(job)}</td>
      <td class="jobs-started">${started}</td>
      <td class="jobs-file" ${file ? `title="${escapeAttribute(file)}"` : ""}>${escapeHTML(fileName(file))}</td>
      ${"body" in job ? `<td>${renderStopJob(job)}</td>` : ""}
    </tr>`;
}

function renderJobStatus(job: JobRow): string {
    const label = escapeHTML(jobStatusLabel(job));
    const linkTitle = escapeAttribute(state.labels.resultCardViewTitle ?? "View Card");
    const cardID = "body" in job ? (job.kind === "warning" ? job.historyCardID : undefined) : job.resultCard && job.id;
    if (cardID) {
        return `<button type="button" class="jobs-status-link" data-job-result-card="${escapeAttribute(cardID)}" title="${linkTitle}">${label}</button>`;
    }
    return label;
}

function jobStatusLabel(job: JobRow): string {
    const labels = state.labels;
    switch (job.kind) {
        case "command":
            return "body" in job && job.waitingForStream ? labels.jobsStatusQueuedLabel ?? "Queued" : labels.jobsStatusRunningLabel ?? "Running";
        case "success":
            return labels.jobsStatusSucceededLabel ?? "Succeeded";
        case "warning": {
            const count = "body" in job ? (job.status ? 0 : job.result?.warnings.length ?? 0) : job.warningCount;
            if (count > 0) {
                const format = count === 1
                    ? labels.jobsStatusWarningOneFormat ?? "Completed · %{count} warning"
                    : labels.jobsStatusWarningManyFormat ?? "Completed · %{count} warnings";
                return formatLabel(format, { count: new Intl.NumberFormat(dateLocale()).format(count) });
            }
            return labels.jobsStatusWarningLabel ?? "Finished with warnings";
        }
        case "cancelled":
            return labels.jobsStatusCancelledLabel ?? "Cancelled";
        case "unknown":
            return labels.jobsStatusUnknownLabel ?? "Status unknown";
        default:
            return labels.jobsStatusFailedLabel ?? "Failed";
    }
}

function formatStartedAt(startedAt: number | undefined): string {
    if (startedAt == null) {
        return "";
    }
    return new Intl.DateTimeFormat(dateLocale(), { dateStyle: "short", timeStyle: "medium" }).format(startedAt);
}

/** The UI locale as a BCP 47 tag; bundle locale files may name it `pt_BR`, and Intl throws on an invalid tag. */
function dateLocale(): string | undefined {
    const code = state.localizationCode.replaceAll("_", "-");
    try {
        return code ? Intl.getCanonicalLocales(code)[0] : undefined;
    }
    catch {
        return undefined;
    }
}

function fileName(path: string): string {
    return path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
}
