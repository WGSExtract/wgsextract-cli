import { api } from "./api.js";
import { networkAllowed } from "../../../shared/network-settings.js";
import { bundlePickerDefaultPath, rememberBundlePickerPath } from "./bundle-picker-memory.js";
import { errorMessage } from "./model.js";
import { clearActionPrecheckCache, clearDataSourceCache, clearFileStateCache } from "./operations-data.js";
import { blockSetupDuringContextChange } from "./operations-setup.js";
import { clearSetupPreflight } from "./operations-setup-preflight.js";
import { chooseLocalPath } from "./path-picker.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal, resetTerminalEntries } from "./terminal.js";

/** Reloads the manifest and re-renders, optionally for another locale. */
export type Bootstrap = (locale?: string) => Promise<void>;

let bundleLoadInFlight = false;
let installedGlobalBundleLoadHandler = false;

export function installGlobalBundleLoadHandler(bootstrap: Bootstrap) {
    if (installedGlobalBundleLoadHandler) {
        return;
    }
    installedGlobalBundleLoadHandler = true;
    window.addEventListener("wgsextract-gui-load-bundle", () => {
        void loadBundleFromPicker(bootstrap);
    });
}

export async function loadBundleFromPicker(bootstrap: Bootstrap) {
    if (bundleLoadInFlight || !networkAllowed(state.networkSettings, "explicit")) {
        return;
    }
    bundleLoadInFlight = true;
    let unblockSetup: (() => void) | undefined;
    try {
        const selectedPath = await chooseLocalPath(
            {
                id: "bundle_root",
                label: "Bundle",
                pathKind: "bundle",
                defaultDirectory: bundlePickerDefaultPath(state.sourceRootPath || state.bundleRootPath || ""),
            },
            "",
        );
        if (!selectedPath) {
            return;
        }
        unblockSetup = blockSetupDuringContextChange();
        await api<void>("/api/bundle/load", {
            method: "POST",
            body: { path: selectedPath },
        });
        rememberBundlePickerPath(selectedPath);
        resetBundleClientState();
        await bootstrap();
        appendTerminal("config", `[bundle] Loaded ${state.manifest?.displayName ?? "bundle"}`, state.sourceRootPath);
        scheduleRender();
    }
    catch (error) {
        appendTerminal("error", "Could not load bundle", errorMessage(error));
        scheduleRender();
    }
    finally {
        unblockSetup?.();
        bundleLoadInFlight = false;
    }
}

function resetBundleClientState() {
    state.activePageID = "";
    clearDataSourceCache();
    clearFileStateCache();
    clearActionPrecheckCache();
    state.actionResultNotices.clear();
    state.setupRun = null;
    clearSetupPreflight();
    state.setupPromptVisible = false;
    state.setupPromptDismissed = false;
    state.aboutDialogVisible = false;
    state.pendingConfirmation = null;
    state.pendingPrerequisites = null;
    state.pendingAlreadyRun = null;
    resetTerminalEntries();
}
