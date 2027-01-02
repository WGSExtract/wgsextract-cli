import { contextValue, displayCommand, firstPathValue, placeholdersIn } from "../../../shared/rendering.js";
import { errorMessage, resolveText } from "./model.js";
import { chooseProblemReport } from "./problem-report.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { api, apiStream } from "./api.js";
import { appendTerminal, appendTerminalOutput, terminalExitStatus, terminalProcessErrorStatus } from "./terminal.js";
import { enableServerJobStop, markJobSubmissionUnknown, runningJobControls, type JobControl } from "./job-controls.js";
import { findTerminalEntry } from "./terminal-output.js";
import { preferredOutput, resultCardOutput, resultNotice, type ResultDocument } from "../../../shared/result-document.js";
import { actionOutcome, jobPrimaryFile } from "../../../shared/job-history.js";
import { openResultCard, openGenomeViewer } from "./feature-modules.js";
import { actionNoticeKey } from "./result-view.js";
import { runSetFieldsAction, setFieldValues } from "./field-selection.js";
import { interpolate } from "../../../shared/rendering.js";
import { checkExistingOutput, holdBackAlreadyRun } from "./operations-already-run.js";
import { clearFileStateCache, clearStorageSummaryCache } from "./operations-data.js";
import { invalidateAfterAction } from "./list-cache.js";
import { prerequisitesInstalled } from "./operations-prerequisites.js";
import { captureBundleToken, isBundleTokenCurrent, type BundleToken } from "./operations-state.js";
import type { ActionReference, ActionSpec, CommandContext, CommandSpec, LastResultDocumentPaths, TerminalEntry, ValueMap } from "../../../shared/types.js";

interface NoticeRun {
    key: string;
}

const latestNoticeRuns = new Map<string, NoticeRun>();

type ActionStreamEvent =
    | { type: "stop-available" }
    | { type: "submission-pending"; jobID: string | null }
    | { type: "start"; command: string; jobID?: string; historyJobID?: string }
    | { type: "output"; text?: string }
    | { type: "complete"; result: { exitCode: number | null; command: string; stderr?: string; resultDocument?: ResultDocument | null; historyCardID?: string; lastResultDocumentPaths?: LastResultDocumentPaths } }
    | { type: "status-unknown"; jobID: string | null }
    | { type: "cancelled" }
    | { type: "error"; error?: string };

export async function runAction(
    action: ActionSpec,
    context: CommandContext,
    reference: ActionReference,
    options: { prerequisitesChecked?: boolean; skipExistingCheck?: boolean; forceRerun?: boolean; opener?: HTMLElement | null } = {},
) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    if (state.manifest?.id === "wgs-extract" && reference.pageID === "settings" && reference.sectionID === "report-issue"
        && action.command?.arguments?.[0] === "report-issue") {
        chooseProblemReport(action, context, reference);
        return;
    }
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
            onConfirm: () => (isBundleTokenCurrent(bundle) ? runAction(confirmedAction, context, reference, options) : Promise.resolve()),
        };
        scheduleRender();
        return;
    }
    if (action.setFields) {
        await runSetFieldsAction(action, context, bundle);
        return;
    }
    if (!action.command && !action.viewerInput) {
        throw new Error("Missing action command.");
    }
    // Reuse fresh permanent outputs on disk: show the existing card/HTML directly, or ask before re-running.
    if (action.command && !options.skipExistingCheck && state.manifest?.resultDocument) {
        const existing = await checkExistingOutput(context, reference);
        if (!existing || !isBundleTokenCurrent(bundle)) {
            return;
        }
        if (existing.kind === "display") {
            if (existing.cardPath) {
                void openResultCard(existing.cardPath, state.labels, {
                    onRerun: () => {
                        if (isBundleTokenCurrent(bundle)) {
                            void runAction(action, context, reference, { skipExistingCheck: true, forceRerun: true });
                        }
                    },
                });
            }
            if (existing.openPath) {
                void api<void>("/api/result/open", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: { path: existing.openPath, reveal: false } }).catch((error: unknown) => {
                    if (!isBundleTokenCurrent(bundle)) return;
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
    if (!isBundleTokenCurrent(bundle)) {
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
    if (action.quiet === true) {
        await runQuietly(action, context, reference, bundle, options.forceRerun);
        return;
    }
    // Only the latest run of an action (or row action) may set its notice; an older run can finish later.
    const noticeRun = { key: actionNoticeKey(reference, context) };
    latestNoticeRuns.set(noticeRun.key, noticeRun);
    state.actionResultNotices.delete(noticeRun.key);
    const inlineTransfer = reference.controlID === "tools"
        || reference.controlID === "reference_data"
        || reference.controlID === "reference_genomes";
    await streamCommand(
        action,
        context,
        "/api/run/stream",
        { action: reference, context, ...(options.forceRerun ? { force: true } : {}) },
        noticeRun,
        { bundleToken: bundle, ...(inlineTransfer ? { silentReveal: true } : {}) },
    );
}

/**
 * Runs a `quiet` action, a small edit such as removing a file from a list: no Jobs entry or Run history, only the
 * refreshed page. A failure still opens an error tab (outside the Jobs list) with the command's output.
 */
async function runQuietly(action: ActionSpec, context: CommandContext, reference: ActionReference, bundle: BundleToken, forceRerun = false) {
    const pageID = state.activePageID;
    let output = "";
    const run: { result?: { exitCode: number | null; command: string } } = {};
    try {
        await apiStream<ActionStreamEvent>(
            "/api/run/stream",
            { action: reference, context, ...(forceRerun ? { force: true } : {}) },
            (event) => {
                if (event.type === "output" && event.text) output += event.text;
                if (event.type === "complete") run.result = event.result;
                if (event.type === "error") throw new Error(event.error ?? "Action failed.");
            },
            { label: "Action stream", bundleGeneration: bundle.bundleGeneration },
        );
        const finished = run.result;
        if (isBundleTokenCurrent(bundle) && finished && finished.exitCode === 0 && action.afterSuccessSetFields) {
            const values = Object.fromEntries(Object.entries(action.afterSuccessSetFields).map(([id, value]) => [id, interpolate(value, context).trim()]));
            await setFieldValues(values, bundle);
        }
        if (isBundleTokenCurrent(bundle) && finished && finished.exitCode !== 0) {
            const id = appendTerminal("error", action.title, [output.trimEnd(), `exit ${finished.exitCode}`].filter(Boolean).join("\n"), finished.command);
            const tab = findTerminalEntry(id);
            if (tab) tab.status = terminalExitStatus(finished.exitCode, finished.command);
        }
    }
    catch (error) {
        if (isBundleTokenCurrent(bundle)) {
            const message = errorMessage(error);
            const id = appendTerminal("error", action.title, [output.trimEnd(), message].filter(Boolean).join("\n"));
            const tab = findTerminalEntry(id);
            if (tab) tab.status = terminalProcessErrorStatus(action.command ? displayCommand(action.command, context) : "", message);
        }
    }
    finally {
        if (isBundleTokenCurrent(bundle)) {
            invalidateAfterAction(action, pageID, context);
            clearFileStateCache();
            clearStorageSummaryCache();
            scheduleRender();
        }
    }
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
    options: { onOutput?: (text: string) => void; signal?: AbortSignal; bundleToken?: BundleToken; silentReveal?: boolean } = {},
): Promise<number | null> {
    const bundle = options.bundleToken ?? captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return null;
    }
    const command = action.command ? displayCommand(action.command, context) : "";
    const pageID = state.activePageID;
    const primaryFile = jobPrimaryFile(action, context, state.manifest);
    const runningID = appendTerminal(
        "command",
        action.title,
        actionTerminalBody(action.title, context, action),
        command,
        {
            ...(primaryFile ? { primaryFile } : {}),
            waitingForStream: true,
            ...(options.silentReveal ? { silentReveal: true } : {}),
        });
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
    let savingFields = false;
    const saveSuccessfulFields = async (): Promise<number | null> => {
        if (!isBundleTokenCurrent(bundle)) return null;
        if (exitCode === 0 && action.afterSuccessSetFields) {
            savingFields = true;
            try {
                const values = Object.fromEntries(Object.entries(action.afterSuccessSetFields).map(([id, value]) => [id, interpolate(value, context).trim()]));
                await setFieldValues(values, bundle);
            } catch (error) {
                if (!isBundleTokenCurrent(bundle)) return null;
                appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
                throw error;
            }
        }
        return exitCode;
    };
    try {
        await apiStream<ActionStreamEvent>(
            endpoint,
            actionRun ? { ...body, runID: runningID } : body,
            (event) => {
                if (!isBundleTokenCurrent(bundle)) return;
                if (event.type === "stop-available") runControl.canDetach = true;
                if (event.type === "complete") {
                    exitCode = event.result.exitCode;
                }
                if (event.type === "output" && event.text) {
                    options.onOutput?.(event.text);
                }
                applyActionEvent(event, action, context, runningID, noticeRun, bundle);
            },
            {
                signal: controller.signal,
                label: "Action stream",
                bundleGeneration: bundle.bundleGeneration,
                onRequest: () => {
                    if (!isBundleTokenCurrent(bundle)) return;
                    if (actionRun) delete runControl.stop;
                    const tab = findTerminalEntry(runningID);
                    if (!tab) return;
                    delete tab.waitingForStream;
                    if (action.serverOperation) tab.pendingJobID = null;
                    scheduleRender();
                },
            },
        );
        return await saveSuccessfulFields();
    }
    catch (error) {
        if (!isBundleTokenCurrent(bundle)) {
            return null;
        }
        // A persistence failure is not a stream failure and must not replay the save.
        if (savingFields) throw error;
        const existing = findTerminalEntry(runningID);
        if (existing?.kind !== "command") {
            return await saveSuccessfulFields();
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
        if (isBundleTokenCurrent(bundle)) {
            invalidateAfterAction(action, pageID, context);
            clearFileStateCache();
            clearStorageSummaryCache();
            scheduleRender();
        }
    }
}

function applyActionEvent(event: ActionStreamEvent, action: ActionSpec, context: CommandContext, runningID: string, noticeRun: NoticeRun | null, bundle: BundleToken) {
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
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
            if (event.historyJobID) tab.historyJobID = event.historyJobID;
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
            tab.kind = actionOutcome(result.exitCode, result.resultDocument, status?.severity === "warning" ? "warning" : "error");
            tab.command = result.command;
            if (result.historyCardID) tab.historyCardID = result.historyCardID;
            if (status) {
                tab.status = status;
            }
            else {
                delete tab.status;
            }
            tab.body = [tab.body, `exit ${result.exitCode}`].filter(Boolean).join("\n");
            if (result.resultDocument !== undefined) {
                applyResultDocument(tab, result.resultDocument, result.exitCode, result.stderr ?? "", noticeRun);
                showResult(action, result.resultDocument, bundle);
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
function showResult(action: ActionSpec, document: ResultDocument | null, bundle: BundleToken) {
    const card = action.resultCard ? resultCardOutput(document) : undefined;
    if (card) {
        void openResultCard(card.path, state.labels);
    }
    const report = preferredOutput(document, action.openOutput);
    if (report) {
        void api<void>("/api/result/open", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: { path: report.path, reveal: false } }).catch((error: unknown) => {
            if (!isBundleTokenCurrent(bundle)) return;
            appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
            scheduleRender();
        });
    }
}

function applyResultDocument(tab: TerminalEntry, document: ResultDocument | null, exitCode: number | null, stderr: string, noticeRun: NoticeRun | null) {
    if (document) {
        tab.result = document;
    }
    const notice = resultNotice(document, exitCode, stderr);
    if (notice && noticeRun && latestNoticeRuns.get(noticeRun.key) === noticeRun) {
        state.actionResultNotices.set(noticeRun.key, notice);
    }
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
    if (["exists", "fileSize", "fileSizeGB", "isBgzf", "isGvcf", "isIndexed", "isSorted", "isUnaligned", "pathExtension", "parentDir", "microarrayMissingY", "microarrayMissingMt"].includes(suffix)) {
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
