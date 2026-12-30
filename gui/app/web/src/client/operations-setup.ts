import { setupResultLine } from "../../../shared/rendering.js";
import { api, apiStream } from "./api.js";
import { errorMessage } from "./model.js";
import { startVisibleInterval } from "./visible-interval.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal, appendTerminalOutput } from "./terminal.js";
import { runningJobControls } from "./job-controls.js";
import { findTerminalEntry } from "./terminal-output.js";
import { clearActionPrecheckCache, clearDataSourceCache } from "./operations-data.js";
import { clearSetupPreflight, resolveSetupPreflight } from "./operations-setup-preflight.js";
import { captureBundleToken, isBundleTokenCurrent, saveStatePatch, type BundleToken } from "./operations-state.js";
import { effectiveNetworkMode, networkAllowed } from "../../../shared/network-settings.js";
import { confirmSetupDownload, fetchNetworkSettings } from "./network-consent.js";
import { checkForUpdates, updateInProgressOrCached } from "./tauri-updater.js";
import { registerSetupStopper } from "./setup-stop.js";
import type { SetupRun, SetupStepResult, TerminalEntry } from "../../../shared/types.js";

let stopSetupElapsedTimer: (() => void) | null = null;
let runningSetup: AbortController | null = null;
let pendingSetup: AbortController | null = null;
let setupFinished: Promise<void> | null = null;
let stoppedForUpdate = false;
let setupContextChanges = 0;
let setupContextRevision = 0;

export function currentSetupContextRevision() {
    return setupContextRevision;
}

/** Pending download consent and preflight apply only to the bundle and workspace that requested them. */
export function blockSetupDuringContextChange() {
    setupContextChanges++;
    setupContextRevision++;
    pendingSetup?.abort();
    clearSetupPreflight();
    return () => {
        setupContextChanges--;
        // The old UI can still receive clicks while a change is in flight.
        setupContextRevision++;
    };
}

export async function runSetup(automatic = false) {
    if (setupContextChanges || pendingSetup || runningSetup || state.setupRun?.status === "running" || !isBundleTokenCurrent(captureBundleToken())) return;
    const request = new AbortController();
    pendingSetup = request;
    const run = executeSetup(automatic, request);
    setupFinished = run.then(() => undefined, () => undefined);
    try {
        await run;
    } finally {
        if (pendingSetup === request) {
            pendingSetup = null;
            setupFinished = null;
            stoppedForUpdate = false;
        }
    }
}

// An update replaces the app while it runs. A Setup it left running would keep the CLI runtime locked, and the
// updated app's Setup could not start, so the updater stops Setup and waits for it before installing. That stop
// is not saved as a failed run, so the updated app runs Setup at launch as it would have.
registerSetupStopper(() => {
    const finished = setupFinished;
    if (!finished) return undefined;
    stoppedForUpdate = true;
    pendingSetup?.abort();
    runningSetup?.abort();
    return finished;
});

async function executeSetup(automatic: boolean, controller: AbortController) {
    const { signal } = controller;
    const setupRevision = state.setupRevision;
    const bundleToken = captureBundleToken();
    if (!isBundleTokenCurrent(bundleToken)) return;
    const contextRevision = currentSetupContextRevision();
    const settings = await fetchNetworkSettings(signal).catch(() => undefined);
    if (signal.aborted || !isBundleTokenCurrent(bundleToken) || !settings || !networkAllowed(settings, automatic ? "startup-setup" : "external")) return;
    const mode = effectiveNetworkMode(settings);
    const allowLargeDownload = mode === "low" && await confirmSetupDownload(signal);
    if (signal.aborted || !isBundleTokenCurrent(bundleToken) || (mode === "low" && !allowLargeDownload)) return;
    // Rerunning setup also checks whether the app itself has an update, when allowed; at startup the launch check does.
    // An update already downloading, installing or downloaded keeps its result, so its bytes are not fetched again.
    if (!automatic && settings.allowUpdateChecks && !updateInProgressOrCached()) {
        void checkForUpdates({ revealOnAvailable: true, requireEnabled: true });
    }
    const preflight = await resolveSetupPreflight(signal, bundleToken);
    if (signal.aborted || !isBundleTokenCurrent(bundleToken)) return;
    if (preflight?.severity === "warning") {
        const setupID = appendTerminal("error", preflight.title ?? state.labels.setupTitle ?? "Setup", preflight.message ?? "");
        state.activeTerminalID = setupID;
        state.setupRun = {
            status: "failed",
            results: [],
            ...(preflight.message != null ? { error: preflight.message } : {}),
            completedAt: new Date().toISOString(),
        };
        await persistSetupRun(bundleToken);
        if (isBundleTokenCurrent(bundleToken)) scheduleRender();
        return;
    }
    const setupID = appendTerminal("command", state.labels.setupTitle ?? "Setup", state.labels.setupRunningTitle ?? "Running setup...", "", { waitingForStream: true });
    state.activeTerminalID = setupID;
    clearSetupElapsedTimer();
    state.setupRun = { status: "running", results: [], currentStepID: null, currentStepStartedAt: null, currentStepElapsedMs: 0 };
    // A new run's outcome decides whether its steps show, not an earlier run's manual toggle.
    state.setupExpanded = null;
    runningSetup = controller;
    runningJobControls.set(setupID, { controller, stop: () => controller.abort() });
    scheduleRender();
    const entry = () => findTerminalEntry(setupID);
    try {
        await apiStream<SetupStreamEvent>(
            "/api/setup/stream",
            { locale: state.localizationCode, automatic, allowLargeDownload, setupRevision },
            (event) => { if (!signal.aborted && isBundleTokenCurrent(bundleToken)) applySetupEvent(event, entry()); },
            {
                signal,
                label: "Setup stream",
                bundleGeneration: bundleToken.bundleGeneration,
                onRequest: () => {
                    if (!isBundleTokenCurrent(bundleToken)) return;
                    const tab = entry();
                    if (tab) delete tab.waitingForStream;
                    scheduleRender();
                },
            },
        );
        if (!signal.aborted && isBundleTokenCurrent(bundleToken) && state.setupRun?.status && state.setupRun.status !== "running") {
            await persistSetupRun(bundleToken);
        }
    }
    catch (error) {
        clearSetupElapsedTimer();
        if (!isBundleTokenCurrent(bundleToken)) return;
        const contextChanged = contextRevision !== currentSetupContextRevision();
        if (contextChanged && (!state.setupRun || state.setupRevision !== setupRevision)) return;
        const message = signal.aborted ? "Setup cancelled." : errorMessage(error);
        const tab = entry();
        if (tab) {
            tab.kind = signal.aborted ? "cancelled" : "error";
            tab.body = [tab.body, message].filter(Boolean).join("\n");
        }
        state.setupRun = { status: "failed", results: state.setupRun?.results ?? [], error: message, completedAt: new Date().toISOString() };
        if (!contextChanged && !stoppedForUpdate) await persistSetupRun(bundleToken);
    }
    finally {
        runningJobControls.delete(setupID);
        if (runningSetup === controller) {
            runningSetup = null;
        }
        // Results from before setup, errors included, may no longer hold now that its tools are installed.
        if (isBundleTokenCurrent(bundleToken) && state.setupRevision === setupRevision) {
            // Repair can finish before a later step fails or is cancelled. A
            // status-refresh failure must never overwrite the Setup outcome.
            if (state.cliRuntimeError) {
                try {
                    const runtime = await api<{ cliRuntimeError?: string; cliRuntimeErrorCode?: string; cliRuntimeReady?: boolean }>("/api/next/setup", { body: {} });
                    if (isBundleTokenCurrent(bundleToken) && state.setupRevision === setupRevision) {
                        state.cliRuntimeError = runtime.cliRuntimeError;
                        state.cliRuntimeErrorCode = runtime.cliRuntimeErrorCode;
                        state.cliRuntimeReady = runtime.cliRuntimeReady === true;
                    }
                } catch { /* Keep the last known repair status, not a failed Setup result. */ }
            }
            clearDataSourceCache();
            clearActionPrecheckCache();
        }
        if (isBundleTokenCurrent(bundleToken)) scheduleRender();
    }
}
function persistSetupRun(bundleToken: BundleToken) {
    return saveStatePatch({ setupRun: state.setupRun }, bundleToken);
}
/** Cancels the running setup, if any; the server terminates the current step's process tree. */
export function cancelSetup() {
    runningSetup?.abort();
}
export async function openBundleWorkspace() {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    await api<void>("/api/open-bundle-workspace", { method: "POST", bundleGeneration: bundle.bundleGeneration, body: {} });
}
type SetupStreamEvent =
    | { type: "step-start"; step: { id: string; label?: string; command?: string } }
    | { type: "output"; text?: string }
    | { type: "step-complete"; result: SetupStepResult & { durationMs?: number } }
    | { type: "complete"; result: SetupRun };

function applySetupEvent(event: SetupStreamEvent, tab: TerminalEntry | undefined) {
    if (!tab) {
        return;
    }
    switch (event.type) {
        case "step-start":
            startSetupElapsedTimer(event.step.id);
            state.setupRun = {
                ...(state.setupRun ?? {}),
                status: "running",
                currentStepID: event.step.id,
                currentStepStartedAt: new Date().toISOString(),
                currentStepElapsedMs: 0,
            };
            tab.body = [tab.body, `==> ${event.step.label}`, `$ ${event.step.command}\n`].filter(Boolean).join("\n");
            break;
        case "output":
            appendTerminalOutput(tab.id, event.text ?? "");
            return;
        case "step-complete":
            clearSetupElapsedTimer();
            state.setupRun = {
                ...(state.setupRun ?? {}),
                status: "running",
                currentStepID: null,
                currentStepStartedAt: null,
                currentStepElapsedMs: event.result.durationMs ?? 0,
                results: [
                    ...(state.setupRun?.results ?? []).filter((result) => result.id !== event.result.id),
                    event.result,
                ],
            };
            tab.body = [tab.body, setupResultLine(event.result)].filter(Boolean).join("\n");
            break;
        case "complete":
            clearSetupElapsedTimer();
            state.setupRun = { ...event.result, completedAt: new Date().toISOString(), currentStepID: null, currentStepStartedAt: null, currentStepElapsedMs: 0 };
            tab.kind = setupJobKind(event.result?.status);
            if (event.result?.error && !tab.body.includes(event.result.error)) {
                tab.body = [tab.body, event.result.error].filter(Boolean).join("\n");
            }
            break;
    }
    scheduleRender();
}

/** A finished setup run's tab and Jobs row: an optional step that failed finishes it with warnings. */
function setupJobKind(status: unknown): string {
    switch (status) {
        case "failed":
            return "error";
        case "warning":
            return "warning";
        default:
            return "success";
    }
}

function startSetupElapsedTimer(stepID: string) {
    clearSetupElapsedTimer();
    const startedAtMs = Date.now();
    stopSetupElapsedTimer = startVisibleInterval(() => {
        if (state.setupRun?.status !== "running" || state.setupRun.currentStepID !== stepID) {
            clearSetupElapsedTimer();
            return;
        }
        state.setupRun = {
            ...state.setupRun,
            currentStepElapsedMs: Date.now() - startedAtMs,
        };
        scheduleRender();
    }, 1000);
}

function clearSetupElapsedTimer() {
    stopSetupElapsedTimer?.();
    stopSetupElapsedTimer = null;
}
