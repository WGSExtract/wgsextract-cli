import { api } from "./api.js";
import { networkAllowed } from "../../../shared/network-settings.js";
import { bundlePickerDefaultPath, rememberBundlePickerPath } from "./bundle-picker-memory.js";
import { desktopText } from "./desktop-text.js";
import { errorMessage } from "./model.js";
import { clearActionPrecheckCache, clearDataSourceCache, clearFileStateCache } from "./operations-data.js";
import { blockSetupDuringContextChange } from "./operations-setup.js";
import { clearSetupPreflight } from "./operations-setup-preflight.js";
import { beginBundleSwitch, type BundleSwitchGuard } from "./operations-state.js";
import { chooseLocalPath } from "./path-picker.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal, resetTerminalEntries } from "./terminal.js";
import { resetWorkspaceLocationState } from "./workspace-location.js";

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
    let switchGuard: BundleSwitchGuard | undefined;
    try {
        const selectedPath = await chooseLocalPath(
            {
                id: "bundle_root",
                label: desktopText("desktop.picker.bundle"),
                pathKind: "bundle",
                defaultDirectory: bundlePickerDefaultPath(state.sourceRootPath || state.bundleRootPath || ""),
            },
            "",
        );
        if (!selectedPath) {
            return;
        }
        unblockSetup = blockSetupDuringContextChange();
        switchGuard = beginBundleSwitch();
        await api("/api/bundle/load", {
            method: "POST",
            body: { path: selectedPath },
        });
        switchGuard.commit();
        rememberBundlePickerPath(selectedPath);
        resetBundleClientState();
        await bootstrap();
        appendTerminal("config", desktopText("desktop.bundleLoaded", {
            name: state.manifest?.displayName ?? desktopText("desktop.picker.bundle"),
        }), state.sourceRootPath);
        scheduleRender();
    }
    catch (error) {
        appendTerminal("error", desktopText("desktop.bundleLoadFailed"), errorMessage(error));
        scheduleRender();
    }
    finally {
        switchGuard?.finish();
        unblockSetup?.();
        bundleLoadInFlight = false;
    }
}

function resetBundleClientState() {
    state.activePageID = "";
    state.autoExpandedSections.clear();
    state.toggledSections.clear();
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
    state.checkingPrerequisites = false;
    state.pendingAlreadyRun = null;
    resetWorkspaceLocationState();
    resetTerminalEntries();
}
