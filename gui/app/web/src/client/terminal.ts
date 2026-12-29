import { escapeAttribute, escapeHTML } from "./dom.js";
import { maxClassicSessionEntries } from "../../../shared/job-history.js";
import type { TerminalEntry, TerminalStatus } from "../../../shared/types.js";
import { formatLabel, renderIcon } from "./model.js";
import { state } from "./state.js";
import { jobsListText, renderJobsList } from "./jobs-list.js";
import { renderResultSummary } from "./result-view.js";
import { renderTerminalTabLabel } from "./terminal-tab-label.js";
import { renderTerminalText } from "./terminal-output.js";
import { renderStopJob, runningJobControls } from "./job-controls.js";
import { revealFirstBasicJob } from "./terminal-visibility.js";
export { appendTerminalOutput, discardPendingTerminalOutput } from "./terminal-output.js";

const maxTerminalTabs = 40;
const maxPersistedBodyChars = 131_072;

function sessionTerminalKey(): string {
    // Old keys omitted the paths, so their output cannot be assigned to a workspace.
    globalThis.sessionStorage?.removeItem(`wgsextractGui.sessionTerminal:${state.manifest?.id ?? "default"}::`);
    return `wgsextractGui.sessionTerminal:v2:${JSON.stringify([state.manifest?.id ?? "default", state.bundleRootPath ?? "", state.usersWorkspacePath ?? ""])}`;
}

export function saveSessionTerminalState(): void {
    const storage = globalThis.sessionStorage;
    if (!storage) return;
    try {
        const tabs = state.terminalEntries;
        const mainBody = tabs[0]?.kind === "main" ? (tabs[0].body ?? "").slice(-maxPersistedBodyChars) : "";
        const openTabIDs = tabs.slice(1).map((t) => t.id).filter((id): id is string => Boolean(id));
        const activeTabID = tabs[state.activeTerminalIndex]?.id ?? "main";
        const jobHistory = state.jobHistory.slice(-maxClassicSessionEntries).map((job) => ({
            ...job,
            body: (job.body ?? "").slice(-maxPersistedBodyChars),
        }));
        storage.setItem(
            sessionTerminalKey(),
            JSON.stringify({ jobHistory, openTabIDs, activeTabID, mainBody }),
        );
    } catch {
        // Ignore storage quota / private-mode errors.
    }
}

export function restoreSessionTerminalState(): void {
    const storage = globalThis.sessionStorage;
    if (!storage || state.jobHistory.length > 0) return;
    try {
        const raw = storage.getItem(sessionTerminalKey());
        if (!raw) return;
        const parsed = JSON.parse(raw) as {
            jobHistory?: TerminalEntry[];
            openTabIDs?: string[];
            activeTabID?: string;
            mainBody?: string;
        };
        if (!Array.isArray(parsed.jobHistory)) return;
        ensureMainTerminal();
        if (parsed.mainBody && state.terminalEntries[0]?.kind === "main") {
            state.terminalEntries[0].body = parsed.mainBody;
        }
        state.jobHistory = parsed.jobHistory.map((job): TerminalEntry => {
            if (job.kind !== "command") return job;
            const sev = job.status?.severity;
            const unfinished = !sev || sev === "running" || sev === "queued";
            return {
                ...job,
                kind: "history",
                ...(unfinished ? { status: { severity: "info", title: "Status unknown" } } : {}),
            };
        });
        const byID = new Map(state.jobHistory.map((job) => [job.id, job]));
        const openTabs: TerminalEntry[] = [state.terminalEntries[0]!];
        for (const id of parsed.openTabIDs ?? []) {
            const job = byID.get(id);
            if (job) openTabs.push(job);
        }
        state.terminalEntries = openTabs;
        const activeIdx = parsed.activeTabID ? openTabs.findIndex((t) => t.id === parsed.activeTabID) : 0;
        state.activeTerminalIndex = activeIdx >= 0 ? activeIdx : 0;
    } catch {
        // Ignore corrupt storage entries.
    }
}

function activeTerminalEntry(): TerminalEntry | undefined {
    const tabs = terminalTabs();
    return tabs[state.activeTerminalIndex] ?? tabs[0];
}
/**
 * The pane shows its row of job tabs, collapsed or not; collapsing hides only the output below them. While
 * the Jobs list itself is showing, its rows already hold those tabs, so the row shows only Jobs.
 */
export function renderTerminalPane() {
    const tabs = terminalTabs();
    const entry = activeTerminalEntry();
    const jobTabs = state.isTerminalVisible && entry?.kind === "main"
        ? []
        : tabs.map((tab, index) => ({ tab, index })).slice(1).reverse();
    const copyLabel = state.labels.terminalCopyTextLabel ?? "Copy terminal text";
    const collapsedBasic = !state.isTerminalVisible && state.uiMode === "basic";
    const runningCount = collapsedBasic ? state.jobHistory.filter((job) => job.kind === "command" && !job.waitingForStream).length : 0;
    const jobsTitle = runningCount > 0
        ? formatLabel(state.labels.terminalRunningCountFormat, { title: state.labels.terminalMainTabTitle, count: runningCount })
        : undefined;
    const textDirection = terminalTextDirection();
    // Collapsed, only the tab row shows: skip building output that can run to a million characters.
    const output = () => entry?.kind === "main"
        ? renderJobsList(entry)
        : `<pre>${renderTerminalText(entry)}</pre>${renderResultSummary(entry?.result)}`;
    return `
    <section class="terminal-panel ${state.isTerminalVisible ? "" : "collapsed"}" aria-label="${escapeHTML(state.labels.terminalCommandOutputLabel)}">
      <header class="terminal-header">
        <span class="terminal-glyph" aria-hidden="true">${renderIcon("terminal", undefined, ">_")}</span>
        <div class="terminal-tabs">
          ${tabs[0] ? renderTerminalTab(tabs[0], 0, jobsTitle) : ""}
          <div class="terminal-job-tabs">
            ${jobTabs.map(({ tab, index }) => renderTerminalTab(tab, index)).join("")}
          </div>
        </div>
        ${state.isTerminalVisible ? renderStopJob(entry) : ""}
        <button type="button" class="terminal-icon-button" data-terminal-copy title="${escapeAttribute(copyLabel)}" aria-label="${escapeAttribute(copyLabel)}">
          <i class="bi bi-copy" aria-hidden="true"></i>
        </button>
        ${state.terminalCopyFeedback ? `<span class="terminal-copy-feedback" role="status">${escapeHTML(state.labels.terminalCopiedTextLabel ?? "Copied!")}</span>` : ""}
        ${renderTerminalToggle()}
      </header>
      ${state.isTerminalVisible
        ? `<div class="terminal-log" data-terminal-log-id="${escapeAttribute(entry?.id ?? "")}" dir="${escapeAttribute(textDirection)}">${output()}</div>`
        : ""}
    </section>
  `;
}
/**
 * One tab chip. Job tabs are rendered newest first into a row-reverse strip one tab high, so the newest
 * sit at the right end and the oldest wrap out of view on the left, whole; the Jobs list still lists them.
 */
function renderTerminalTab(tab: TerminalEntry, index: number, title?: string): string {
    const close = tab.kind === "main"
        ? ""
        : `<button type="button" class="terminal-tab-close" data-terminal-tab-close="${index}" aria-label="${escapeAttribute(formatLabel(state.labels.terminalCloseTabLabelFormat ?? "Close log for %{title}", { title: tab.title }))}">×</button>`;
    return `
      <span class="terminal-tab-wrap ${index === state.activeTerminalIndex ? "active" : ""} ${escapeAttribute(tab.kind)}">
        <button type="button" class="terminal-tab" data-terminal-tab="${index}" ${tab.status ? `data-tooltip="${escapeAttribute(terminalStatusTooltip(tab.status))}"` : ""}>
          ${title === undefined ? renderTerminalTabLabel(tab) : escapeHTML(title)}
        </button>
        ${close}
      </span>`;
}
/** The text the Copy button copies: the active tab's output, or the job list on the Jobs tab. */
export function activeTerminalCopyText(): string {
    const entry = activeTerminalEntry();
    return entry?.kind === "main" ? jobsListText(entry) : entry?.body ?? "";
}
/** Makes a job's tab the active one at the right end of the tab row, where it is always in view, reopening it if it was closed. */
export function openJob(id: string) {
    const job = state.jobHistory.find((entry) => entry.id === id);
    if (!job) {
        return;
    }
    const [main, ...rest] = terminalTabs();
    state.terminalEntries = main ? [main, ...capTabs([...rest.filter((entry) => entry.id !== id), job])] : [job];
    state.activeTerminalIndex = state.terminalEntries.length - 1;
}
export function terminalTextDirection() {
    return state.manifest?.terminalTextDirection === "rtl" ? "rtl" : "ltr";
}
/** Opens a terminal tab. A "command" tab is a job: it is timestamped and listed on the Jobs tab. */
export function appendTerminal(kind: string, title: unknown, body = "", command = "", details: Pick<TerminalEntry, "primaryFile" | "waitingForStream"> & { silentReveal?: boolean } = {}): string {
    ensureMainTerminal();
    if (kind === "config") {
        const main = state.terminalEntries[0];
        if (!main) {
            throw new Error("Main terminal was not initialized.");
        }
        main.body = [main.body, title, body].filter(Boolean).join("\n");
        state.activeTerminalIndex = 0;
        return "main";
    }
    const { silentReveal, ...entryDetails } = details;
    const id = crypto.randomUUID();
    const entry: TerminalEntry = { id, kind, title: String(title ?? ""), body, command, ...entryDetails };
    if (kind === "command") {
        if (!silentReveal) {
            revealFirstBasicJob();
        }
        entry.startedAt = Date.now();
        const history = [...state.jobHistory, entry];
        // Trim older finished jobs without losing reopenable logs or recovery IDs.
        let excess = history.length - maxClassicSessionEntries;
        state.jobHistory = excess > 0
            ? history.filter((job) => job.kind === "command" || job.kind === "unknown" || excess-- <= 0)
            : history;
    }
    const [main, ...rest] = state.terminalEntries;
    state.terminalEntries = main ? [main, ...capTabs([...rest, entry])] : [entry];
    if (!silentReveal) {
        state.activeTerminalIndex = Math.max(0, state.terminalEntries.length - 1);
    }
    return id;
}
/**
 * Keeps at most 40 tabs besides Jobs, dropping the oldest finished ones first, then the oldest running ones
 * (a running job whose tab drops off still updates its Jobs row).
 */
function capTabs(tabs: TerminalEntry[]): TerminalEntry[] {
    const kept = [...tabs];
    while (kept.length > maxTerminalTabs - 1) {
        // Never the newest tab, which just opened.
        const finished = kept.slice(0, -1).findIndex((tab) => tab.kind !== "command");
        kept.splice(finished < 0 ? 0 : finished, 1);
    }
    return kept;
}
export function resetTerminalEntries() {
    for (const { controller } of runningJobControls.values()) {
        controller.abort();
    }
    runningJobControls.clear();
    state.terminalEntries = [];
    state.jobHistory = [];
    state.checkedJobs = new Set();
    state.activeTerminalIndex = 0;
    ensureMainTerminal();
}
export function terminalTabs(): TerminalEntry[] {
    ensureMainTerminal();
    return state.terminalEntries;
}
export function ensureMainTerminal() {
    if (state.terminalEntries[0]?.kind === "main") {
        state.terminalEntries[0].id ??= "main";
        state.terminalEntries[0].title = state.labels.terminalMainTabTitle ?? "Jobs";
        return;
    }
    const hadEntries = state.terminalEntries.length > 0;
    state.terminalEntries.unshift({
        id: "main",
        kind: "main",
        title: state.labels.terminalMainTabTitle ?? "Jobs",
        body: "",
        command: "main",
    });
    state.activeTerminalIndex = hadEntries ? state.activeTerminalIndex + 1 : 0;
}
export function closeTerminalTab(index: number) {
    if (index <= 0 || index >= state.terminalEntries.length) {
        return;
    }
    state.terminalEntries.splice(index, 1);
    if (state.activeTerminalIndex === index) {
        state.activeTerminalIndex = Math.max(0, index - 1);
    }
    else if (state.activeTerminalIndex > index) {
        state.activeTerminalIndex -= 1;
    }
    state.activeTerminalIndex = Math.min(state.activeTerminalIndex, state.terminalEntries.length - 1);
    saveSessionTerminalState();
}

/** Collapses the pane to its row of tabs (down arrow) or expands it again (up arrow). */
export function renderTerminalToggle(): string {
    const title = escapeAttribute(terminalToggleTitle());
    const icon = state.isTerminalVisible ? renderIcon("chevron.down", undefined, "⌄") : renderIcon("chevron.up", undefined, "⌃");
    return `<button type="button" class="terminal-icon-button" data-terminal-toggle aria-expanded="${state.isTerminalVisible}" title="${title}" aria-label="${title}">${icon}</button>`;
}
function terminalToggleTitle(): string {
    return state.isTerminalVisible
        ? state.labels.terminalHideOutputLabel ?? "Hide Command Output"
        : state.labels.terminalShowOutputLabel ?? "Show Command Output";
}
export function terminalExitStatus(exitCode: number | null, command: string): TerminalStatus {
    const reference = state.exitCodeReference.get(Number(exitCode));
    const severity = reference?.severity === "warning" ? "warning" : "error";
    const blurb = reference?.summary ?? state.labels.terminalNonzeroExitSummary;
    return {
        severity,
        symbol: severity === "warning" ? "▲" : "✕",
        title: reference?.title ?? formatLabel(state.labels.terminalExitCodeTitleFormat, { code: exitCode }),
        ...(blurb != null ? { blurb } : {}),
        detail: formatLabel(state.labels.terminalExitDetailFormat, { command, code: exitCode }),
    };
}
export function terminalProcessErrorStatus(command: string, message: string): TerminalStatus {
    return {
        severity: "error",
        symbol: "✕",
        ...(state.labels.terminalProcessErrorTitle != null ? { title: state.labels.terminalProcessErrorTitle } : {}),
        ...(state.labels.terminalProcessErrorSummary != null ? { blurb: state.labels.terminalProcessErrorSummary } : {}),
        detail: `${command}\n${message}`,
    };
}
export function terminalStatusTooltip(status: TerminalStatus): string {
    return `${status.title}\n${status.blurb}\n\n${status.detail}`;
}
