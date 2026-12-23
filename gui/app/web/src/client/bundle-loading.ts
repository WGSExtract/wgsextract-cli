import { api } from "./api.js";
import { networkAllowed } from "../../../shared/network-settings.js";
import { setActionInvocations } from "./action-invocations.js";
import { bundlePickerDefaultPath, rememberBundlePickerPath } from "./bundle-picker-memory.js";
import { desktopText } from "./desktop-text.js";
import { closeGenePage, closeGenomeViewer, closeResultCard } from "./feature-modules.js";
import { errorMessage } from "./model.js";
import { clearActionPrecheckCache, clearDataSourceCache, clearFileStateCache } from "./operations-data.js";
import { blockSetupDuringContextChange } from "./operations-setup.js";
import { clearSetupPreflight } from "./operations-setup-preflight.js";
import { beginBundleSwitch, syncBundleSwitchingUI, type BundleSwitchGuard } from "./operations-state.js";
import { chooseLocalPath } from "./path-picker.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal, resetTerminalEntries } from "./terminal.js";
import { resetWorkspaceLocationState } from "./workspace-location.js";

/** Reloads the manifest and re-renders, optionally for another locale; returns `false` if loading failed. */
export type Bootstrap = (locale?: string) => Promise<boolean | void>;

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
    let bootstrapSucceeded = false;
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
            bundleGeneration: null,
            body: { path: selectedPath },
        });
        switchGuard.commit();
        rememberBundlePickerPath(selectedPath);
        resetBundleClientState();
        const loaded = await bootstrap();
        bootstrapSucceeded = loaded !== false;
        if (bootstrapSucceeded) {
            appendTerminal("config", desktopText("desktop.bundleLoaded", {
                name: state.manifest?.displayName ?? desktopText("desktop.picker.bundle"),
            }), state.sourceRootPath);
            scheduleRender();
        }
    }
    catch (error) {
        appendTerminal("error", desktopText("desktop.bundleLoadFailed"), errorMessage(error));
        scheduleRender();
    }
    finally {
        switchGuard?.finish(bootstrapSucceeded);
        unblockSetup?.();
        bundleLoadInFlight = false;
    }
}

function resetBundleClientState() {
    closeResultCard();
    closeGenomeViewer();
    closeGenePage();
    if (typeof document !== "undefined") {
        const app = document.querySelector<HTMLElement>("#app");
        if (app) {
            setActionInvocations(app);
        }
    }
    state.activePageID = "";
    state.bundleStateStale = false;
    state.autoExpandedSections.clear();
    state.toggledSections.clear();
    state.libraryFilters.clear();
    state.libraryHideRows.clear();
    state.librarySorts.clear();
    state.setupExpanded = null;
    state.storageSummaryRequested = false;
    state.terminalCopyFeedback = false;
    state.uiSwitchError = undefined;
    clearDataSourceCache();
    clearFileStateCache();
    clearActionPrecheckCache();
    state.actionResultNotices.clear();
    state.setupRun = null;
    state.cliRuntimeReady = false;
    state.cliRuntimeError = undefined;
    state.cliRuntimeErrorCode = undefined;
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
    // Closing sibling overlays restores `app.inert = false`; re-assert the switching busy/inert gate.
    syncBundleSwitchingUI();
}
