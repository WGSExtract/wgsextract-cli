import { normalizeUIMode } from "../../../shared/ui-mode.js";
import { addAllowedFolder, applyAllowedFolders, removeAllowedFolder, saveIntendedUse } from "./allowed-folders.js";
import { api } from "./api.js";
import { installGlobalBundleLoadHandler, loadBundleFromPicker, type Bootstrap } from "./bundle-loading.js";
import { delegateControls, requiredDataset } from "./delegated-controls.js";
import { normalizeColorTheme, normalizeIconSet } from "./icons.js";
import { runningJobControls } from "./job-controls.js";
import { clearDataSourceCache, clearFileStateCache, cancelSetup, openBundleWorkspace, persistBundleState, requestStorageSummary, retryActionPrecheck, retryDataSource, runSetup } from "./operations.js";
import { currentSetupContextRevision } from "./operations-setup.js";
import { captureBundleToken, isBundleTokenCurrent, persistSectionExpansion, type BundleToken } from "./operations-state.js";
import { clearSelection } from "./field-selection.js";
import { scheduleRender } from "./rerender.js";
import { confirmSetupProblemReport } from "./setup-report.js";
import { state } from "./state.js";
import { applyUIModeTerminalVisibility } from "./terminal-visibility.js";
import { saveSessionTerminalState } from "./terminal.js";
import { dismissSetupPrompt, setupPageID } from "./view/setup.js";

export function bindNavigationEvents(root: HTMLElement, bootstrap: Bootstrap) {
    installGlobalBundleLoadHandler(bootstrap);
    delegateControls(root, "click", {
        "[data-page-id]": async (button) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            state.activePageID = requiredDataset(button, "pageId");
            clearFileStateCache();
            await persistAndRender(bundle);
        },
        "[data-ui-mode]": (button) => selectUIMode(requiredDataset(button, "uiMode")),
        "[data-ui-switch]": () => switchToNewUI(false),
        "[data-ui-switch-once]": () => switchToNewUI(true),
        "[data-selection-clear]": () => clearSelection(),
        "[data-run-setup]": async () => { await runSetup(); },
        "[data-cancel-setup]": () => { cancelSetup(); },
        "[data-report-setup-problem]": () => { confirmSetupProblemReport(); },
        "[data-setup-global-start], [data-setup-prompt-run]": async () => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            const setupContext = currentSetupContextRevision();
            state.setupPromptVisible = false;
            state.setupPromptDismissed = true;
            state.activePageID = setupPageID();
            await persistAndRender(bundle);
            if (isBundleTokenCurrent(bundle) && setupContext === currentSetupContextRevision()) await runSetup();
        },
        "[data-setup-prompt-dismiss]": () => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            dismissSetupPrompt();
        },
        "[data-open-bundle-workspace]": () => openBundleWorkspace(),
        "[data-storage-summary-check]": () => requestStorageSummary(),
        "[data-allow-folder-add]": async () => { await addAllowedFolder(); },
        "[data-allow-folder-remove]": async (button) => { await removeAllowedFolder(requiredDataset(button, "allowFolderRemove")); },
        "[data-allow-folder-apply]": async () => { await applyAllowedFolders(); },
        "[data-load-bundle]": () => loadBundleFromPicker(bootstrap),
        "[data-result-open-setup], [data-open-setup-review]": async (button) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            state.activePageID = setupPageID();
            if (button.hasAttribute("data-open-setup-review")) state.setupExpanded = true;
            await persistAndRender(bundle);
        },
        "[data-sidebar-toggle]": () => {
            state.isSidebarVisible = !state.isSidebarVisible;
            localStorage.setItem("wgsextractGui.sidebarVisible", state.isSidebarVisible ? "true" : "false");
            scheduleRender();
        },
        "[data-section-toggle]": async (button) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            const key = requiredDataset(button, "sectionToggle");
            button.focus({ preventScroll: true });
            if (state.uiMode === "advanced") {
                const save = persistSectionExpansion({ [key]: button.getAttribute("aria-expanded") !== "true" }, bundle);
                scheduleRender();
                await save;
            } else {
                if (!state.toggledSections.delete(key)) state.toggledSections.add(key);
                scheduleRender();
            }
        },
        "[data-expand-all-sections]": async (button) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            const toggles = [...root.querySelectorAll<HTMLElement>("[data-section-toggle]")];
            const setupToggle = root.querySelector<HTMLElement>("[data-setup-toggle]");
            const shouldExpand = button.dataset.expandAllMode !== "collapse"
                && (toggles.some((toggle) => toggle.getAttribute("aria-expanded") !== "true")
                    || (setupToggle != null && setupToggle.getAttribute("aria-expanded") !== "true"));
            if (setupToggle) {
                state.setupExpanded = shouldExpand;
            }
            const expanded = Object.fromEntries(toggles
                .map((toggle) => [requiredDataset(toggle, "sectionToggle"), shouldExpand]));
            const save = persistSectionExpansion(expanded, bundle);
            scheduleRender();
            await save;
        },
        "[data-setup-toggle]": (button) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            state.setupExpanded = button.getAttribute("aria-expanded") !== "true";
            scheduleRender();
        },
        "[data-retry-source]": (button) => { retryDataSource(requiredDataset(button, "retrySource")); },
        "[data-retry-precheck]": (button) => { retryActionPrecheck(requiredDataset(button, "retryPrecheck")); },
    });
    delegateControls(root, "keydown", {
        "[data-ui-mode]": (button, event) => {
            if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            event.preventDefault();
            const other = normalizeUIMode(button.dataset.uiMode) === "basic" ? "advanced" : "basic";
            // Focus moves first so rendering restores it on the newly selected mode.
            root.querySelector<HTMLElement>(`[data-ui-mode="${other}"]`)?.focus();
            return selectUIMode(other);
        },
    });
    delegateControls<"change", HTMLSelectElement>(root, "change", {
        "[data-ui-preference]": async (picker) => {
            const bundle = captureBundleToken();
            if (state.savingUIPreference || !isBundleTokenCurrent(bundle)) return;
            state.savingUIPreference = true;
            picker.disabled = true;
            try {
                const { ui } = await api<{ ui: "classic" | "next" }>("/api/ui-preference", { bundleGeneration: null, body: { ui: picker.value } });
                if (isBundleTokenCurrent(bundle) && state.uiPreference !== undefined) state.uiPreference = ui;
            } finally {
                state.savingUIPreference = false;
                if (isBundleTokenCurrent(bundle)) scheduleRender();
            }
        },
        "[data-locale-picker]": async (picker) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            clearDataSourceCache();
            const useSystemDefault = picker.value === "__system__";
            state.localizationCode = useSystemDefault ? "" : picker.value;
            state.usingSystemDefaultLocale = useSystemDefault;
            await persistBundleState({}, bundle);
            if (!isBundleTokenCurrent(bundle)) return;
            await bootstrap(useSystemDefault ? undefined : picker.value);
        },
        "[data-icon-set-picker]": async (picker) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            state.iconSet = normalizeIconSet(picker.value);
            await persistAndRender(bundle);
        },
        "[data-color-theme-picker]": async (picker) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            state.colorTheme = normalizeColorTheme(picker.value);
            await persistAndRender(bundle);
        },
        "[data-web-font-picker]": async (picker) => {
            const bundle = captureBundleToken();
            if (!isBundleTokenCurrent(bundle)) return;
            state.webUIFont = picker.value === "sfPro" ? "sfPro" : "system";
            await persistAndRender(bundle);
        },
        "[data-use-type-picker]": async (picker) => {
            await saveIntendedUse(picker.value);
        },
    });
}

async function switchToNewUI(once: boolean) {
    const bundle = captureBundleToken();
    if (state.uiPreference === undefined || state.savingUIPreference || !isBundleTokenCurrent(bundle)) return;
    if ([...runningJobControls.values()].some((run) => !run.canDetach)) {
        state.uiSwitchError = "busy";
        scheduleRender();
        return;
    }
    state.savingUIPreference = true;
    state.uiSwitchError = undefined;
    scheduleRender();
    try {
        if (!once) {
            try {
                const { ui } = await api<{ ui: "classic" | "next" }>("/api/ui-preference", { bundleGeneration: null, body: { ui: "next" } });
                if (!isBundleTokenCurrent(bundle)) return;
                state.uiPreference = ui;
            } catch {
                if (isBundleTokenCurrent(bundle)) state.uiSwitchError = "save";
                return;
            }
        }
        const runIDs = [...runningJobControls].filter(([, run]) => run.canDetach).map(([id]) => id);
        if (runIDs.length) {
            await api("/api/run/detach", { bundleGeneration: null, body: { runIDs } });
            if (!isBundleTokenCurrent(bundle)) return;
        }
        if ([...runningJobControls.keys()].some((id) => !runIDs.includes(id))) {
            state.uiSwitchError = "busy";
            return;
        }
        saveSessionTerminalState();
        try {
            sessionStorage.setItem("wgse-from-classic", "1");
        } catch {
            // sessionStorage may be unavailable.
        }
        location.replace("/next/");
    } catch {
        if (isBundleTokenCurrent(bundle)) state.uiSwitchError = "detach";
    } finally {
        if (!isBundleTokenCurrent(bundle)) {
            state.savingUIPreference = false;
        } else if (state.uiSwitchError) {
            state.savingUIPreference = false;
            scheduleRender();
        }
    }
}

/** Switches between Basic and Advanced and saves the choice, so the app restarts in the same mode. */
async function selectUIMode(value: string) {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) return;
    const mode = normalizeUIMode(value);
    if (mode === state.uiMode) return;
    state.uiMode = mode;
    clearFileStateCache();
    applyUIModeTerminalVisibility();
    await persistAndRender(bundle);
}

/** Redraws immediately so navigation and mode changes do not stall behind disk writes. */
async function persistAndRender(bundleToken: BundleToken = captureBundleToken()) {
    if (!isBundleTokenCurrent(bundleToken)) return;
    scheduleRender();
    await persistBundleState({}, bundleToken);
}
