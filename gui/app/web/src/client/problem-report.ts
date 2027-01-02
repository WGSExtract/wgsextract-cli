import { contextValue } from "../../../shared/rendering.js";
import type { ActionReference, ActionSpec, CommandContext, PendingConfirmation } from "../../../shared/types.js";
import { api, ApiResponseError } from "./api.js";
import { desktopText } from "./desktop-text.js";
import { commandContext } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";

interface Preview {
    id: string;
    url: string;
    local: string;
    shortened: boolean;
    logStatus: string;
}

function failureMessage(error: unknown) {
    if (error instanceof ApiResponseError) {
        if (error.status === 403) return desktopText("desktop.report.blocked");
        if (error.body && typeof error.body === "object" && "code" in error.body) {
            if (error.body.code === "report_update_required") return desktopText("desktop.report.update");
            if (error.body.code === "report_too_large") return desktopText("desktop.report.oversized");
        }
    }
    return desktopText("desktop.report.failed");
}

function reportInputs(context: CommandContext) {
    const text = (key: string) => String(contextValue(context, key) ?? "");
    return {
        lastFailed: text("report_last_failed") === "--last-failed",
        title: text("report_title"),
        description: text("report_description"),
        logLines: text("report_log_lines"),
        maxUrlLength: text("report_max_url_length"),
    };
}

/** Keep the mode and the draft only in the current dialog, never in saved controls or terminal history. */
export function chooseProblemReport(action: ActionSpec, context: CommandContext, reference: ActionReference) {
    if (state.pendingConfirmation) return;
    const bundle = captureBundleToken();
    const inputs = reportInputs(context);
    const signature = (source: CommandContext) => JSON.stringify([reportInputs(source), source.lastResultDocumentPaths, source.setupReady]);
    const original = signature(context);
    const current = () => isBundleTokenCurrent(bundle) && original === signature(commandContext());
    const invocation = { action, reference, context };
    const confirm = action.confirm;
    const show = (dialog: PendingConfirmation) => {
        state.pendingConfirmation = dialog;
        scheduleRender();
    };
    const failed = (error?: unknown, reportPreview?: PendingConfirmation["reportPreview"]) => {
        if (!isBundleTokenCurrent(bundle) || state.pendingConfirmation) return;
        show({
            title: action.title ?? "",
            ...(reportPreview ? { reportPreview } : {}),
            message: failureMessage(error),
            input: "", invocation, onConfirm: () => {}, dismissOnly: true,
        });
    };
    const choice: PendingConfirmation = {
        title: action.title ?? "", invocation, input: "", reportMode: "redacted",
        message: desktopText("desktop.report.privacy"),
        confirmButtonTitle: desktopText("desktop.report.preview"),
        onConfirm: async () => {
            const mode = choice.reportMode;
            if (!mode || !current()) return failed();
            const waiting: PendingConfirmation = {
                title: desktopText("desktop.report.preparing"), input: "", invocation, dismissOnly: true, onConfirm: () => {},
            };
            show(waiting);
            try {
                const draft = await api<Preview>("/api/classic/problem-report/preview", {
                    bundleGeneration: bundle.bundleGeneration, body: { ...inputs, mode },
                });
                if (state.pendingConfirmation !== waiting) return;
                state.pendingConfirmation = null;
                if (!current() || mode !== choice.reportMode) return failed();
                const target = new URL(draft.url);
                const fields = Array.from(target.searchParams, ([name, value]) => `${name}: ${value}`).join("\n\n");
                const reportPreview = { logStatus: draft.logStatus, local: draft.local, shortened: draft.shortened, fields: `${target.origin}${target.pathname}\n\n${fields}` };
                const title = desktopText(mode === "full" ? "desktop.report.full" : "desktop.report.redacted");
                show({
                    title, reportPreview,
                    message: confirm?.message ?? desktopText("desktop.report.offline"),
                    input: "", invocation,
                    confirmButtonTitle: confirm?.confirmButtonTitle ?? desktopText("desktop.menu.closeWindows"),
                    onConfirm: async () => {
                        if (!confirm) return;
                        if (!current() || mode !== choice.reportMode) return failed();
                        try {
                            await api("/api/classic/problem-report/open", {
                                bundleGeneration: bundle.bundleGeneration, body: { id: draft.id, confirmed: true, mode },
                            });
                            if (isBundleTokenCurrent(bundle) && !state.pendingConfirmation) {
                                show({ title, reportPreview, invocation, input: "", dismissOnly: true,
                                    cancelButtonTitle: desktopText("desktop.menu.closeWindows"), onConfirm: () => {} });
                            }
                        } catch (error) {
                            failed(error, reportPreview);
                        }
                    },
                });
            } catch (error) {
                if (state.pendingConfirmation !== waiting) return;
                state.pendingConfirmation = null;
                failed(error);
            }
        },
    };
    show(choice);
}
