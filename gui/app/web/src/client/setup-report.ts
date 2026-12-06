import { setupStepsForPlatform } from "../../../shared/setup-platforms.js";
import { api } from "./api.js";
import { desktopText } from "./desktop-text.js";
import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";

const OUTPUT_LINES = 60;

/**
 * The bundle's own Report a Problem runs the CLI that setup installs. Until setup has succeeded, a setup problem can
 * still be reported: the app opens a pre-filled issue from the setup results it saved.
 */
export function canReportSetupProblem() {
    const status = state.setupRun?.status;
    return Boolean(state.manifest?.setup?.problemReport?.url) && status !== "ok" && status !== "warning" && status !== "running";
}

/** The report's title and text, in English for the maintainers who read it; the server adds versions and redacts. */
export function setupProblem() {
    const run = state.setupRun;
    const steps = setupStepsForPlatform(state.manifest?.setup?.steps ?? []);
    const label = (id: string) => steps.find((step) => step.id === id)?.label || id;
    const failed = run?.results?.find((result) => result.status === "failed");
    const title = failed ? `Setup failed: ${label(failed.id)}` : run?.status === "failed" ? "Setup failed" : "Setup problem";
    const lines = [`Setup status: ${run?.status ?? "not run"}`];
    if (run?.error) lines.push(`Error: ${run.error}`);
    for (const result of run?.results ?? []) {
        const exit = result.exitCode == null ? "" : ` (exit ${result.exitCode})`;
        lines.push("", `${label(result.id)}: ${result.status ?? "unknown"}${exit}`);
        const output = [result.stdout, result.stderr].filter(Boolean).join("\n").trim();
        if (output && result.status !== "ok") lines.push("```", lastLines(output, OUTPUT_LINES), "```");
    }
    return { title, details: lines.join("\n") };
}

export function confirmSetupProblemReport() {
    const bundle = captureBundleToken();
    if (state.pendingConfirmation || !canReportSetupProblem() || !isBundleTokenCurrent(bundle)) return;
    state.pendingConfirmation = {
        title: desktopText("desktop.setupReport.confirmTitle"),
        message: desktopText("desktop.setupReport.confirmMessage"),
        confirmButtonTitle: desktopText("desktop.setupReport.confirmButton"),
        input: "",
        onConfirm: async () => {
            if (!isBundleTokenCurrent(bundle)) return;
            const title = desktopText("desktop.setupReport.title");
            try {
                await api("/api/setup/report-problem", { bundleGeneration: bundle.bundleGeneration, body: setupProblem() });
            } catch (error) {
                if (!isBundleTokenCurrent(bundle)) return;
                state.activeTerminalID = appendTerminal("error", title, errorMessage(error));
                scheduleRender();
            }
        },
    };
    scheduleRender();
}

function lastLines(text: string, count: number) {
    const lines = text.split(/\r?\n/);
    return lines.length > count ? ["[...]", ...lines.slice(-count)].join("\n") : text;
}
