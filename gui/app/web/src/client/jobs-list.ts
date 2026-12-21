import { escapeAttribute, escapeHTML } from "./dom.js";
import { renderStopJob } from "./job-controls.js";
import { formatLabel } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent, saveStatePatch, type BundleToken } from "./operations-state.js";
import { state } from "./state.js";
import { saveSessionTerminalState } from "./terminal.js";
import { renderTerminalTabLabel } from "./terminal-tab-label.js";
import type { JobSummary } from "../../../shared/job-history.js";
import type { TerminalEntry } from "../../../shared/types.js";

type JobRow = TerminalEntry | JobSummary;

/** A Jobs list row's key in `state.checkedJobs`: this session's jobs and Run history entries apart. */
function jobKey(job: JobRow): string {
    return `${"body" in job ? "live" : "saved"}:${job.id}`;
}

/** A running (or queued) job can't be deleted from the list; it is stopped first. */
function deletable(job: JobRow): boolean {
    return job.kind !== "command";
}

/** The keys of the rows Delete can remove, this session's and Run history's. */
function deletableKeys(): string[] {
    return [...state.jobHistory, ...state.savedJobHistory].filter(deletable).map(jobKey);
}

export function renderJobsList(main: TerminalEntry | undefined): string {
    const labels = state.labels;
    const keys = deletableKeys();
    const checked = keys.filter((key) => state.checkedJobs.has(key));
    const selectAllLabel = escapeAttribute(labels.jobsSelectAllLabel ?? "Check all the jobs listed");
    // One box heads the list (the first table's checkbox column) and checks or unchecks every row.
    const selectAll = `<input type="checkbox" data-jobs-select-all aria-label="${selectAllLabel}" title="${selectAllLabel}"
        ${keys.length && checked.length === keys.length ? "checked" : ""} ${keys.length ? "" : "disabled"}>`;
    const live = renderJobsTable(state.jobHistory, undefined, selectAll);
    const history = renderJobsTable(state.savedJobHistory, labels.jobsHistoryLabel ?? "Run history", state.jobHistory.length ? "" : selectAll);
    const deleteTooltip = checked.length ? labels.jobsDeleteTooltip ?? "" : labels.jobsDeleteDisabledLabel ?? "";
    const actions = keys.length
        ? `<div class="jobs-actions"><span data-tooltip="${escapeAttribute(deleteTooltip)}">
            <button type="button" class="secondary-button" data-jobs-delete ${checked.length ? "" : "disabled"}>${escapeHTML(labels.jobsDeleteActionLabel ?? "Delete")}</button>
          </span></div>`
        : "";
    const list = live + history ? live + history + actions : `<p class="jobs-empty">${escapeHTML(labels.jobsEmptyLabel ?? "")}</p>`;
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

function renderJobsTable(jobs: JobRow[], caption?: string, selectAll = ""): string {
    if (!jobs.length) return "";
    const labels = state.labels;
    // The Actions column (Stop job…) shows only while a row has an action.
    const actions = !caption && jobs.some((job) => "body" in job && renderStopJob(job));
    return `<table class="jobs-table">
      ${caption ? `<caption class="jobs-history-heading">${escapeHTML(caption)}</caption>` : ""}
      <thead><tr>
        <th scope="col" class="jobs-check">${selectAll}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnJobLabel ?? "Job")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnStatusLabel ?? "Status")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnStartedLabel ?? "Started")}</th>
        <th scope="col">${escapeHTML(labels.jobsColumnFileLabel ?? "File")}</th>
        ${actions ? `<th scope="col">${escapeHTML(labels.jobsColumnActionsLabel ?? "Actions")}</th>` : ""}
      </tr></thead>
      <tbody>${[...jobs].reverse().map((job) => renderJobRow(job, actions)).join("")}</tbody>
    </table>`;
}

function renderJobRow(job: JobRow, actions: boolean): string {
    const startedMs = toTimestampMs(job.startedAt);
    const started = startedMs == null ? "" : `<time datetime="${escapeAttribute(new Date(startedMs).toISOString())}">${escapeHTML(formatStartedAt(startedMs))}</time>`;
    const file = job.primaryFile ?? "";
    const title = renderTerminalTabLabel(job);
    const jobTitle = "body" in job
        ? `<button type="button" class="terminal-tab-wrap jobs-tab ${escapeAttribute(job.kind)}" data-job-open="${escapeAttribute(job.id)}">${title}</button>`
        : `<span class="jobs-history-job">${title}</span>`;
    const key = jobKey(job);
    const check = `<input type="checkbox" data-job-check="${escapeAttribute(key)}" aria-label="${escapeAttribute(job.title)}"
        ${state.checkedJobs.has(key) ? "checked" : ""} ${deletable(job) ? "" : "disabled"}>`;
    return `<tr class="jobs-row ${escapeAttribute(job.kind)}">
      <td class="jobs-check">${check}</td>
      <td>${jobTitle}</td>
      <td class="jobs-status">${renderJobStatus(job)}</td>
      <td class="jobs-started">${started}</td>
      <td class="jobs-file" ${file ? `title="${escapeAttribute(file)}"` : ""}>${escapeHTML(fileName(file))}</td>
      ${actions ? `<td>${"body" in job ? renderStopJob(job) : ""}</td>` : ""}
    </tr>`;
}

/** The select-all box: checks every row Delete can remove, or none. */
export function setAllJobsChecked(checked: boolean) {
    state.checkedJobs = new Set(checked ? deletableKeys() : []);
}

export function setJobChecked(key: string, checked: boolean) {
    const next = new Set(state.checkedJobs);
    checked ? next.add(key) : next.delete(key);
    state.checkedJobs = next;
}

/**
 * Delete: takes the checked jobs off the list, this session's (and their tabs) and Run history's, the saved
 * entry of a run from this session too. Output files and result cards on disk are left as they are.
 */
export async function deleteCheckedJobs(bundleToken: BundleToken = captureBundleToken()) {
    if (!isBundleTokenCurrent(bundleToken)) {
        return;
    }
    const checked = state.checkedJobs;
    const live = state.jobHistory.filter((job) => deletable(job) && checked.has(jobKey(job)));
    const liveIDs = new Set(live.map((job) => job.id));
    const savedIDs = [
        ...state.savedJobHistory.filter((job) => checked.has(jobKey(job))).map((job) => job.id),
        ...live.flatMap((job) => job.historyJobID ? [job.historyJobID] : []),
    ];
    const active = state.terminalEntries[state.activeTerminalIndex];
    state.jobHistory = state.jobHistory.filter((job) => !liveIDs.has(job.id));
    state.terminalEntries = state.terminalEntries.filter((entry) => !liveIDs.has(entry.id));
    state.activeTerminalIndex = Math.max(0, state.terminalEntries.findIndex((entry) => entry === active));
    state.savedJobHistory = state.savedJobHistory.filter((job) => !savedIDs.includes(job.id));
    saveSessionTerminalState();
    state.checkedJobs = new Set();
    if (savedIDs.length) {
        await saveStatePatch({ removedJobIDs: savedIDs }, bundleToken);
    }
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

function toTimestampMs(value: number | string | undefined): number | undefined {
    if (value == null) {
        return undefined;
    }
    const ms = typeof value === "string" ? Date.parse(value) : value;
    return Number.isFinite(ms) ? ms : undefined;
}

function formatStartedAt(startedAt: number | string | undefined): string {
    const ms = toTimestampMs(startedAt);
    if (ms == null) {
        return "";
    }
    return new Intl.DateTimeFormat(dateLocale(), { dateStyle: "short", timeStyle: "medium" }).format(ms);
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
