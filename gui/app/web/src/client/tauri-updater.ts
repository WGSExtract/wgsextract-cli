import { api } from "./api.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { networkAllowed } from "../../../shared/network-settings.js";
import { fetchNetworkSettings } from "./network-consent.js";
import { isTauriRuntime } from "./platform.js";
import { stopRunningSetup } from "./setup-stop.js";
import type { UpdateRights } from "../../../shared/app-types.js";

type TauriInvoke = <T>(command: string, args?: Record<string, unknown>) => Promise<T>;
type TauriListen = <T>(
    event: string,
    handler: (event: { payload: T }) => void
) => Promise<() => void>;

type TauriGlobal = Window & {
    __TAURI__?: {
        core?: { invoke?: TauriInvoke };
        event?: { listen?: TauriListen };
    };
};

type UpdateCheckResponse = {
    currentVersion: string;
    availableVersion?: string | null;
    updateRid?: number | null;
    body?: string | null;
    updateRights?: UpdateRights;
};

type UpdateCheckError = { code: string; detail: string };

type UpdateDownloadResponse = {
    bytesRid: number;
};

type UpdateProgressEvent = {
    event: string;
    version: string;
    downloadedBytes: number;
    contentLength?: number | null;
    percent?: number | null;
};

let initialized = false;
let startupRequested = false;
let startupScheduled = false;
let checkPromise: Promise<void> | null = null;
let activeNativeOp: "check" | "download" | "install" | null = null;

export function initializeTauriUpdater(checkAtLaunch = true) {
    startupRequested ||= checkAtLaunch;
    if (initialized) {
        scheduleStartupUpdate();
        return;
    }
    initialized = true;
    void initializeTauriUpdaterWhenReady();
}

async function initializeTauriUpdaterWhenReady() {
    const tauri = await waitForTauriAPI();
    state.update.supported = Boolean(tauri);
    if (!tauri) {
        return;
    }
    void tauri.event.listen<UpdateProgressEvent>("gfc-update-progress", ({ payload }) => {
        applyProgressEvent(payload);
        scheduleRender();
    });
    void tauri.event.listen<UpdateMenuCheckEvent>("gfc-update-menu-check", ({ payload }) => {
        applyMenuCheckResult(payload);
        scheduleRender();
    });
    window.addEventListener("wgsextract-gui-check-for-updates", () => {
        void fetchNetworkSettings().then((settings) => {
            if (networkAllowed(settings, "external")) return tauri.core.invoke("gfc_update_check_from_menu");
        }).catch(console.error);
    });
    scheduleStartupUpdate();
}

export async function syncNativeStrings() {
    if (!isTauriRuntime(window as TauriGlobal)) return;
    const strings = state.labels.desktopStrings;
    const manifest = state.manifest;
    if (!strings) return;
    const tauri = await waitForTauriAPI();
    if (tauri && state.labels.desktopStrings === strings && state.manifest === manifest) {
        await tauri.core.invoke("gfc_set_native_strings", { strings, allowBundleLoader: manifest?.hideBundleLoader !== true });
    }
}

function scheduleStartupUpdate() {
    if (!startupRequested || startupScheduled || !state.update.supported || !state.autoUpdate) return;
    startupScheduled = true;
    const delay = Math.max(0, Number(state.autoUpdateDelaySeconds) || 0);
    window.setTimeout(() => {
        void checkForUpdates({
            activity: "startup-update",
            revealOnAvailable: true,
            autoDownloadAndInstall: Boolean(state.autoAcceptUpdate),
            quietOnError: true,
        });
    }, delay * 1000);
}

export function isUpdateButtonVisible() {
    const update = state.update;
    return update.supported && ["checking", "available", "downloading", "downloaded", "installing", "error"].includes(update.status);
}

export function toggleUpdatePopover(afterRender?: () => void) {
    state.update.popoverVisible = !state.update.popoverVisible;
    scheduleRender(afterRender);
}

export function dismissUpdatePopover(afterRender?: () => void) {
    if (!state.update.popoverVisible) {
        return;
    }
    state.update.popoverVisible = false;
    scheduleRender(afterRender);
}

type UpdateMenuCheckEvent = { currentVersion?: string; availableVersion?: string };

/**
 * File > Check for Updates runs in the native app and shows its own dialogs. Its result still sets the version the
 * sidebar compares against, so declining a found update leaves the version red, and finding none clears a stale one.
 * An update this window is already handling keeps its state.
 */
export function applyMenuCheckResult(payload: UpdateMenuCheckEvent) {
    if (payload.currentVersion) state.update.currentVersion = payload.currentVersion;
    if (updateInProgressOrCached() || activeNativeOp !== null
        || state.update.status === "checking" || state.update.status === "available") return;
    state.update.checked = true;
    state.update.availableVersion = payload.availableVersion ?? "";
    state.update.status = payload.availableVersion ? state.update.status : "none";
}

type UpdateCheckOptions = {
    activity?: "startup-update";
    revealOnAvailable?: boolean;
    autoDownloadAndInstall?: boolean;
    /** Setup is not an explicit check: honor the preference again after its confirmation. */
    requireEnabled?: boolean;
    /** A startup check nobody asked for: when it fails (offline, say), leave no error button behind. */
    quietOnError?: boolean;
};

/**
 * An update is being downloaded or installed, or its downloaded bytes are kept for a retry. A new check would close
 * those resources and download again, so Rerun Setup leaves the update as it is.
 */
export function updateInProgressOrCached(): boolean {
    return state.update.bytesRid != null || ["downloading", "downloaded", "installing"].includes(state.update.status);
}

export async function checkForUpdates(options: UpdateCheckOptions = {}) {
    if (checkPromise) {
        return checkPromise;
    }
    checkPromise = runUpdateCheck(options).finally(() => {
        checkPromise = null;
    });
    return checkPromise;
}

async function runUpdateCheck(options: UpdateCheckOptions) {
    if (activeNativeOp !== null || state.update.status === "downloading" || state.update.status === "installing") return;
    const freshSettings = await fetchNetworkSettings().catch(() => undefined);
    if (!freshSettings || (options.requireEnabled && !freshSettings.allowUpdateChecks)
        || !networkAllowed(freshSettings, options.activity ?? "external")) return;
    // Refresh the cached remote data-catalog.json quietly alongside update checks when opted in.
    if (networkAllowed(freshSettings, "startup-update")) {
        void api("/api/data-catalog/refresh", { body: {} }).catch(() => {});
    }
    if (activeNativeOp !== null || state.update.status === "downloading" || state.update.status === "installing") return;
    const tauri = tauriAPI();
    if (!tauri) {
        state.update.supported = false;
        return;
    }
    activeNativeOp = "check";
    state.update.supported = true;
    state.update.checked = true;
    state.update.status = "checking";
    state.update.errorDetail = "";
    scheduleRender();
    try {
        const priorUpdateRid = state.update.updateRid ?? null;
        const priorBytesRid = state.update.bytesRid ?? null;
        const result = await tauri.core.invoke<UpdateCheckResponse>("gfc_update_check", {
            priorUpdateRid,
            priorBytesRid,
        });
        activeNativeOp = null;
        state.update.currentVersion = result.currentVersion || state.applicationVersion || "";
        state.update.availableVersion = result.availableVersion || "";
        state.update.updateRid = result.updateRid ?? null;
        state.update.body = result.body || "";
        state.update.rights = result.updateRights ?? "allowed";
        state.update.bytesRid = null;
        state.update.downloadedBytes = 0;
        state.update.contentLength = null;
        state.update.percent = null;
        if (result.availableVersion && result.updateRid != null) {
            state.update.status = "available";
            state.update.popoverVisible = Boolean(options.revealOnAvailable);
            scheduleRender();
            if (options.autoDownloadAndInstall && state.update.rights !== "needsAdministrator") {
                await waitForAutoActionDelay();
                if (await downloadUpdate("auto")) {
                    await waitForAutoActionDelay();
                    await installUpdate();
                }
            }
            return;
        }
        state.update.status = "none";
        state.update.popoverVisible = false;
    } catch (error) {
        const failure = updateCheckError(error);
        const message = failure?.detail ?? updateErrorDetail(error);
        if (failure?.code === "not-configured") {
            state.update.supported = false;
            state.update.status = "none";
            state.update.popoverVisible = false;
            console.info("Updater disabled:", message);
            return;
        }
        if (options.quietOnError) {
            state.update.status = "idle";
            state.update.popoverVisible = false;
            console.warn("Startup update check failed:", message);
            return;
        }
        state.update.status = "error";
        state.update.failure = "check";
        state.update.errorDetail = message;
        state.update.popoverVisible = Boolean(options.revealOnAvailable);
        console.error("Update check failed:", error);
    } finally {
        if (activeNativeOp === "check") activeNativeOp = null;
        scheduleRender();
    }
}

export async function downloadUpdate(acceptedBy = "user") {
    const activity = acceptedBy === "auto" ? "startup-download" : "external";
    const requestedRid = state.update.updateRid;
    if (requestedRid == null || state.update.bytesRid != null || activeNativeOp !== null
        || ["checking", "downloading", "installing"].includes(state.update.status)) return;
    // The connection can change while the update check (or auto-install delay) runs.
    const freshSettings = await fetchNetworkSettings().catch(() => undefined);
    if (!freshSettings || !networkAllowed(freshSettings, activity)) return;
    const tauri = tauriAPI();
    if (!tauri || state.update.updateRid !== requestedRid || activeNativeOp !== null
        || ["checking", "downloading", "installing"].includes(state.update.status)) {
        return;
    }
    // If a previous download already completed, skip re-downloading to avoid
    // orphaning the existing downloaded bytes resource.
    if (state.update.bytesRid != null) {
        return;
    }
    activeNativeOp = "download";
    state.update.status = "downloading";
    state.update.errorDetail = "";
    state.update.downloadedBytes = 0;
    state.update.contentLength = null;
    state.update.percent = null;
    state.update.popoverVisible = true;
    scheduleRender();
    try {
        const result = await tauri.core.invoke<UpdateDownloadResponse>("gfc_update_download", {
            updateRid: requestedRid,
            acceptedBy,
        });
        if (state.update.updateRid !== requestedRid) {
            return;
        }
        state.update.bytesRid = result.bytesRid;
        state.update.status = "downloaded";
        state.update.percent = 100;
        return true;
    } catch (error) {
        if (state.update.updateRid !== requestedRid) {
            return;
        }
        state.update.status = "error";
        state.update.failure = "download";
        state.update.errorDetail = updateErrorDetail(error);
        console.error("Update download failed:", error);
    } finally {
        if (activeNativeOp === "download") activeNativeOp = null;
        scheduleRender();
    }
}

export async function installUpdate() {
    const tauri = tauriAPI();
    const { updateRid, bytesRid } = state.update;
    if (!tauri || activeNativeOp !== null || ["checking", "downloading", "installing"].includes(state.update.status)
        || updateRid == null || bytesRid == null) {
        return;
    }
    activeNativeOp = "install";
    state.update.status = "installing";
    state.update.errorDetail = "";
    state.update.popoverVisible = true;
    scheduleRender();
    try {
        const stoppingSetup = stopRunningSetup();
        if (stoppingSetup) await stoppingSetup;
        if (state.update.updateRid !== updateRid || state.update.bytesRid !== bytesRid) {
            return;
        }
        await tauri.core.invoke("gfc_update_install", {
            updateRid,
            bytesRid,
        });
    } catch (error) {
        if (state.update.updateRid !== updateRid || state.update.bytesRid !== bytesRid) {
            return;
        }
        state.update.status = "error";
        state.update.failure = "install";
        state.update.errorDetail = updateErrorDetail(error);
        console.error("Update install failed:", error);
        scheduleRender();
    } finally {
        if (activeNativeOp === "install") activeNativeOp = null;
    }
}

function applyProgressEvent(event: UpdateProgressEvent) {
    if (event.version && !state.update.availableVersion) {
        state.update.availableVersion = event.version;
    }
    if (typeof event.downloadedBytes === "number" && event.downloadedBytes > 0) {
        state.update.downloadedBytes = event.downloadedBytes;
    }
    state.update.contentLength = event.contentLength ?? state.update.contentLength;
    if (typeof event.percent === "number") {
        state.update.percent = Math.max(0, Math.min(100, event.percent));
    }
    if (event.event === "finished") {
        state.update.percent = 100;
    }
}

function updateCheckError(error: unknown): UpdateCheckError | undefined {
    if (error && typeof error === "object" && "code" in error && "detail" in error
        && typeof error.code === "string" && typeof error.detail === "string") {
        return { code: error.code, detail: error.detail };
    }
}

function updateErrorDetail(error: unknown) {
    return error instanceof Error ? error.message : String(error);
}

function tauriAPI() {
    const tauri = (window as TauriGlobal).__TAURI__;
    if (typeof tauri?.core?.invoke !== "function" || typeof tauri?.event?.listen !== "function") {
        return null;
    }
    return {
        core: { invoke: tauri.core.invoke },
        event: { listen: tauri.event.listen },
    };
}

async function waitForTauriAPI() {
    if (!isTauriRuntime(window as TauriGlobal)) return null;
    const deadline = Date.now() + 10_000;
    let tauri = tauriAPI();
    while (!tauri && Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 100));
        tauri = tauriAPI();
    }
    return tauri;
}

function waitForAutoActionDelay() {
    const delay = Math.max(0, Number(state.autoUpdateActionDelaySeconds) || 0);
    return new Promise<void>((resolve) => window.setTimeout(resolve, delay * 1000));
}
