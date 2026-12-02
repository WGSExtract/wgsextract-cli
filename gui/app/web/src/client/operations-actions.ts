import { contextValue, displayCommand, firstPathValue, placeholdersIn } from "../../../shared/rendering.js";
import { controlWithID, errorMessage, resolveText } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { api, apiStream } from "./api.js";
import { appendTerminal, appendTerminalOutput, terminalExitStatus, terminalProcessErrorStatus } from "./terminal.js";
import { enableServerJobStop, markJobSubmissionUnknown, runningJobControls, type JobControl } from "./job-controls.js";
import { findTerminalEntry } from "./terminal-output.js";
import { preferredOutput, resultCardOutput, resultNotice, type ResultDocument } from "../../../shared/result-document.js";
import { openResultCard } from "./result-card-dialog.js";
import { actionNoticeKey } from "./result-view.js";
import { openGenomeViewer } from "./genome-viewer-launcher.js";
import { checkExistingOutput, holdBackAlreadyRun } from "./operations-already-run.js";
import { clearFileStateCache } from "./operations-data.js";
import { invalidateAfterAction } from "./list-cache.js";
import { prerequisitesInstalled } from "./operations-prerequisites.js";
import type { ActionReference, ActionSpec, CommandContext, CommandSpec, LastResultDocumentPaths, TerminalEntry, ValueMap } from "../../../shared/types.js";

interface NoticeRun {
    key: string;
}

const latestNoticeRuns = new Map<string, NoticeRun>();

type ActionStreamEvent =
    | { type: "stop-available" }
    | { type: "submission-pending"; jobID: string | null }
    | { type: "start"; command: string; jobID?: string }
    | { type: "output"; text?: string }
    | { type: "complete"; result: { exitCode: number; command: string; stderr?: string; resultDocument?: ResultDocument | null; lastResultDocumentPaths?: LastResultDocumentPaths } }
    | { type: "status-unknown"; jobID: string | null }
    | { type: "cancelled" }
    | { type: "error"; error?: string };

export async function runAction(
    action: ActionSpec,
    context: CommandContext,
    reference: ActionReference,
    options: { prerequisitesChecked?: boolean; skipExistingCheck?: boolean; forceRerun?: boolean; opener?: HTMLElement | null } = {},
) {
    const { confirm } = action;
    if (confirm) {
        const { confirm: _confirm, ...confirmedAction } = action;
        state.pendingConfirmation = {
            ...confirm,
            title: resolveText(confirm.title ?? action.title, context),
            confirmButtonTitle: confirm.confirmButtonTitle ?? action.title ?? "",
            requiredText: resolveText(confirm.requiredText, context),
            ...(confirm.message ? { message: resolveText(confirm.message, context) } : {}),
            ...(confirm.prompt != null ? { prompt: resolveText(confirm.prompt, context) } : {}),
            ...(action.iconName != null ? { iconName: action.iconName } : {}),
            ...(action.textIcon != null ? { textIcon: action.textIcon } : {}),
            destructive: action.role === "destructive",
            invocation: { action, reference, context },
            input: "",
            onConfirm: () => runAction(confirmedAction, context, reference, options),
        };
        scheduleRender();
        return;
    }
    if (!action.command && !action.viewerInput) {
        throw new Error("Missing action command.");
    }
    // Reuse fresh permanent outputs on disk: show the existing card/HTML directly, or ask before re-running.
    if (action.command && !options.skipExistingCheck && state.manifest?.resultDocument) {
        const existing = await checkExistingOutput(context, reference);
        if (!existing) {
            return;
        }
        if (existing.kind === "display") {
            if (existing.cardPath) {
                void openResultCard(existing.cardPath, state.labels, {
                    onRerun: () => void runAction(action, context, reference, { skipExistingCheck: true, forceRerun: true }),
                });
            }
            if (existing.openPath) {
                void api<void>("/api/result/open", { method: "POST", body: { path: existing.openPath, reveal: false } }).catch((error: unknown) => {
                    appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
                    scheduleRender();
                });
                if (!existing.cardPath) {
                    holdBackAlreadyRun(action, context, reference, existing.outputs ?? [existing.openPath], existing.finishedAt);
                }
            }
            return;
        }
        if (existing.kind === "already-run") {
            holdBackAlreadyRun(action, context, reference, existing.outputs, existing.finishedAt);
            return;
        }
    }
    // Without a check the tab opens at once, as it always has.
    const checked = options.prerequisitesChecked || !state.manifest?.prerequisites;
    if (!checked && !(await prerequisitesInstalled(action, context, reference, {
        ...(options.skipExistingCheck ? { skipExistingCheck: true } : {}),
        ...(options.forceRerun ? { forceRerun: true } : {}),
    }))) {
        return;
    }
    if (action.viewerInput) {
        const key = action.viewerInput;
        const fieldEl = typeof document !== "undefined" && typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? document.querySelector<HTMLInputElement>(`[data-field-id="${CSS.escape(key)}"]`)
            : null;
        const value = firstPathValue(contextValue(context, key) ?? state.fieldValues[key] ?? fieldEl?.value ?? "");
        const escapedId = typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? CSS.escape(String(action.id ?? ""))
            : String(action.id ?? "");
        const opener = options.opener
            ?? (typeof document !== "undefined" ? document.querySelector<HTMLElement>(`[data-action-id="${escapedId}"]`) : null)
            ?? (typeof document !== "undefined" ? document.querySelector<HTMLElement>("[data-genome-viewer-open]") : null);
        if (opener) {
            openGenomeViewer(state.localizationCode, state.labels, opener, value);
        }
        return;
    }
    // Only the latest run of an action (or row action) may set its notice; an older run can finish later.
    const noticeRun = { key: actionNoticeKey(reference, context) };
    latestNoticeRuns.set(noticeRun.key, noticeRun);
    state.actionResultNotices.delete(noticeRun.key);
    await streamCommand(
        action,
        context,
        "/api/run/stream",
        { action: reference, context, ...(options.forceRerun ? { force: true } : {}) },
        noticeRun,
    );
}

/**
 * Runs a command on the server with `endpoint`, streaming it into a new terminal tab described by `action`.
 * Resolves to its exit code, or null when it couldn't run or was cancelled.
 */
export async function streamCommand(
    action: ActionSpec,
    context: CommandContext,
    endpoint: string,
    body: Record<string, unknown>,
    noticeRun: NoticeRun | null = null,
    options: { onOutput?: (text: string) => void; signal?: AbortSignal } = {},
): Promise<number | null> {
    const command = action.command ? displayCommand(action.command, context) : "";
    const pageID = state.activePageID;
    const runningID = appendTerminal(
        "command",
        action.title,
        actionTerminalBody(action.title, context, action),
        command,
        { ...primaryFileDetail(action, context), waitingForStream: true });
    const controller = new AbortController();
    const forwardAbort = () => controller.abort();
    if (options.signal?.aborted) {
        controller.abort();
    } else {
        options.signal?.addEventListener("abort", forwardAbort, { once: true });
    }
    const actionRun = endpoint === "/api/run/stream";
    const runControl: JobControl = {
        controller,
        stop: () => controller.abort(),
    };
    runningJobControls.set(runningID, runControl);
    scheduleRender();
    let exitCode: number | null = null;
    try {
        await apiStream<ActionStreamEvent>(
            endpoint,
            actionRun ? { ...body, runID: runningID } : body,
            (event) => {
                if (event.type === "complete") {
                    exitCode = event.result.exitCode;
                }
                if (event.type === "output" && event.text) {
                    options.onOutput?.(event.text);
                }
                applyActionEvent(event, action, context, runningID, noticeRun);
            },
            {
                signal: controller.signal,
                label: "Action stream",
                onRequest: () => {
                    if (actionRun) delete runControl.stop;
                    const tab = findTerminalEntry(runningID);
                    if (!tab) return;
                    delete tab.waitingForStream;
                    if (action.serverOperation) tab.pendingJobID = null;
                    scheduleRender();
                },
            },
        );
        return exitCode;
    }
    catch (error) {
        const existing = findTerminalEntry(runningID);
        if (existing?.kind !== "command") {
            return exitCode;
        }
        const unconfirmedID = existing.serverJobID ?? existing.pendingJobID;
        if (unconfirmedID !== undefined) {
            markJobSubmissionUnknown(existing, unconfirmedID);
            return null;
        }
        if (controller.signal.aborted) {
            existing.kind = "cancelled";
            return null;
        }
        const failedCommand = existing.command || command;
        const message = errorMessage(error);
        // Updated in place: the Jobs list holds this same entry.
        Object.assign(existing, {
            kind: "error",
            title: action.title ?? "Action",
            command: failedCommand,
            body: [
                existing.body || actionExecutionLine(action.title, context, action),
                message,
            ].join("\n"),
            status: terminalProcessErrorStatus(failedCommand, message),
        });
        return null;
    }
    finally {
        options.signal?.removeEventListener("abort", forwardAbort);
        runningJobControls.delete(runningID);
        invalidateAfterAction(action, pageID, context);
        clearFileStateCache();
        scheduleRender();
    }
}

function applyActionEvent(event: ActionStreamEvent, action: ActionSpec, context: CommandContext, runningID: string, noticeRun: NoticeRun | null) {
    const tab = findTerminalEntry(runningID);
    if (!tab) {
        return;
    }
    switch (event.type) {
        case "stop-available":
            enableServerJobStop(tab, (signal) => api<void>("/api/run/stop", { body: { runID: runningID }, signal }));
            break;
        case "submission-pending":
            tab.pendingJobID = event.jobID;
            return;
        case "start":
            delete tab.pendingJobID;
            if (event.jobID !== undefined) tab.serverJobID = event.jobID;
            tab.command = event.command;
            tab.body = [
                `$ ${event.command}`,
                actionExecutionLine(action.title, context, action),
                "[running] Started.",
            ].join("\n") + "\n";
            break;
        case "output":
            appendTerminalOutput(runningID, event.text ?? "");
            return;
        case "complete": {
            delete tab.pendingJobID;
            delete tab.serverJobID;
            const result = event.result;
            const status = result.exitCode === 0 ? undefined : terminalExitStatus(result.exitCode, result.command);
            tab.kind = result.exitCode === 0 ? "success" : status?.severity ?? "error";
            tab.command = result.command;
            if (status) {
                tab.status = status;
            }
            else {
                delete tab.status;
            }
            tab.body = [tab.body, `exit ${result.exitCode}`].filter(Boolean).join("\n");
            if (result.resultDocument !== undefined) {
                applyResultDocument(tab, result.resultDocument, result.exitCode, result.stderr ?? "", noticeRun);
                showResult(action, result.resultDocument);
            }
            if (result.lastResultDocumentPaths) {
                state.lastResultDocumentPaths = result.lastResultDocumentPaths;
            }
            break;
        }
        case "status-unknown":
            markJobSubmissionUnknown(tab, event.jobID);
            break;
        case "cancelled":
            delete tab.pendingJobID;
            delete tab.serverJobID;
            tab.kind = "cancelled";
            break;
        case "error":
            delete tab.pendingJobID;
            delete tab.serverJobID;
            throw new Error(event.error ?? "Action failed.");
    }
    scheduleRender();
}

/**
 * What an analysis action shows when its run ends, even while the terminal is collapsed: its result card
 * (`resultCard`) in the app, or a report the tool wrote (`openOutput`) in the system's default app.
 */
function showResult(action: ActionSpec, document: ResultDocument | null) {
    const card = action.resultCard ? resultCardOutput(document) : undefined;
    if (card) {
        void openResultCard(card.path, state.labels);
    }
    const report = preferredOutput(document, action.openOutput);
    if (report) {
        void api<void>("/api/result/open", { method: "POST", body: { path: report.path, reveal: false } }).catch((error: unknown) => {
            appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
            scheduleRender();
        });
    }
}

function applyResultDocument(tab: TerminalEntry, document: ResultDocument | null, exitCode: number, stderr: string, noticeRun: NoticeRun | null) {
    if (document) {
        tab.result = document;
    }
    const notice = resultNotice(document, exitCode, stderr);
    if (notice && noticeRun && latestNoticeRuns.get(noticeRun.key) === noticeRun) {
        state.actionResultNotices.set(noticeRun.key, notice);
    }
}

/**
 * The job's main input for the Jobs list: the action's `primaryInput` placeholder, else the first file path
 * control the command uses. Blank when there is none.
 */
function primaryFileDetail(action: ActionSpec, context: CommandContext): { primaryFile?: string } {
    const candidates = action.primaryInput
        ? [action.primaryInput]
        : action.command
            ? actionCommandPlaceholders(action.command).map(inputValueKey).filter(isFilePathControl)
            : [];
    for (const key of candidates) {
        const value = String(contextValue(context, key) ?? "").trim();
        if (value) {
            return { primaryFile: value };
        }
    }
    return {};
}
function isFilePathControl(key: string): boolean {
    const control = controlWithID(key);
    return control?.kind === "path" && control.pathType !== "directory";
}
function actionTerminalBody(title: unknown, context: CommandContext, action: ActionSpec | null = null) {
    return [
        actionExecutionLine(title, context, action),
        "[queued] Preparing command environment...",
    ].join("\n");
}
function actionExecutionLine(title: unknown, context: CommandContext, action: ActionSpec | null = null) {
    return `[action] Executing action "${title}" with inputs ${actionInputSummary(context, action)}`;
}
function actionInputSummary(context: CommandContext, action: ActionSpec | null = null) {
    const entries: string[] = [];
    const seen = new Set<string>();
    if (action?.command) {
        for (const placeholder of actionCommandPlaceholders(action.command)) {
            addPlaceholderInputEntry(entries, seen, placeholder, context);
        }
    }
    else {
        addInputEntries(entries, seen, context.fieldValues, context);
        addInputEntries(entries, seen, context.checkedOptions, context);
        addInputEntries(entries, seen, context.rowValues, context);
        addInputEntries(entries, seen, context.configValues, context);
    }
    return entries.length ? entries.join(", ") : "(none)";
}
function actionCommandPlaceholders(command: CommandSpec) {
    return placeholdersIn([
        command.executable,
        ...(command.arguments ?? []),
        ...(command.optionalArguments ?? []).flat(),
    ]).filter((placeholder) => !["bundleRoot", "bundleWorkspace", "home"].includes(placeholder));
}
function addPlaceholderInputEntry(entries: string[], seen: Set<string>, placeholder: string, context: CommandContext) {
    const key = inputValueKey(placeholder);
    const rawValue = key === placeholder ? contextValue(context, placeholder) : contextValue(context, key);
    const text = String(rawValue ?? "").trim();
    if (!text) {
        return;
    }
    const label = inputLabel(key, context);
    const displayValue = displayInputValue(key, label, text);
    const dedupeKey = `${normalizedInputLabelKey(key)}\u0000${label}\u0000${displayValue}`;
    if (seen.has(dedupeKey)) {
        return;
    }
    seen.add(dedupeKey);
    entries.push(`${label}=${displayValue}`);
}
function addInputEntries(entries: string[], seen: Set<string>, values: ValueMap | undefined, context: CommandContext) {
    for (const [key, value] of Object.entries(values ?? {})) {
        const text = String(value ?? "").trim();
        const label = inputLabel(key, context);
        const displayValue = displayInputValue(key, label, text);
        const dedupeKey = `${normalizedInputLabelKey(key)}\u0000${label}\u0000${displayValue}`;
        if (!text || seen.has(dedupeKey)) {
            continue;
        }
        seen.add(dedupeKey);
        entries.push(`${label}=${displayValue}`);
    }
}
function displayInputValue(key: string, label: string, value: string) {
    return isSensitiveInput(key, label) ? "<redacted>" : value;
}
function isSensitiveInput(key: string, label: string) {
    const haystack = `${normalizedInputLabelKey(key)} ${label}`.toLowerCase();
    return ["token", "secret", "password", "passphrase", "api_key", "apikey", "api key", "private_key", "private key"].some((marker) => haystack.includes(marker));
}
function inputValueKey(placeholder: string) {
    const separator = placeholder.lastIndexOf(".");
    if (separator < 0 || separator === placeholder.length - 1) {
        return placeholder;
    }
    const suffix = placeholder.slice(separator + 1);
    if (["exists", "fileSize", "fileSizeGB", "isBgzf", "isGvcf", "isIndexed", "isSorted", "isUnaligned", "pathExtension", "parentDir"].includes(suffix)) {
        return placeholder.slice(0, separator);
    }
    return placeholder;
}
function inputLabel(key: string, context: CommandContext) {
    return String(context.placeholderLabels?.[normalizedInputLabelKey(key)] ?? prettifyInputKey(key));
}
function normalizedInputLabelKey(key: string) {
    if (key.startsWith("row.")) {
        return key.slice(4);
    }
    if (key.startsWith("config.")) {
        return key.slice(7);
    }
    const separator = key.lastIndexOf(".");
    if (separator < 0 || separator === key.length - 1) {
        return key;
    }
    const suffix = key.slice(separator + 1);
    return suffix === "fileSize" || suffix === "fileSizeGB" || suffix === "all" || suffix === "extra"
        ? key.slice(0, separator)
        : key;
}
function prettifyInputKey(key: string) {
    return key
        .replace(/^(row|config)\./, "")
        .replace(/[._-]+/g, " ")
        .replace(/\b\w/g, (letter) => letter.toUpperCase());
}
