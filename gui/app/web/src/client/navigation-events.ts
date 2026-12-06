import { normalizeUIMode } from "../../../shared/ui-mode.js";
import { api } from "./api.js";
import { installGlobalBundleLoadHandler, loadBundleFromPicker, type Bootstrap } from "./bundle-loading.js";
import { delegateControls, requiredDataset } from "./delegated-controls.js";
import { normalizeColorTheme, normalizeIconSet } from "./icons.js";
import { runningJobControls } from "./job-controls.js";
import { clearDataSourceCache, clearFileStateCache, cancelSetup, openBundleWorkspace, persistBundleState, retryActionPrecheck, retryDataSource, runSetup } from "./operations.js";
import { currentSetupContextRevision } from "./operations-setup.js";
import { captureBundleToken, isBundleTokenCurrent, persistSectionExpansion, type BundleToken } from "./operations-state.js";
import { clearSelection } from "./field-selection.js";
import { scheduleRender } from "./rerender.js";
import { confirmSetupProblemReport } from "./setup-report.js";
import { state } from "./state.js";
import { applyUIModeTerminalVisibility } from "./terminal-visibility.js";
import { dismissSetupPrompt, setupPageID } from "./view/setup.js";

export function bindNavigationEvents(root: HTMLElement, bootstrap: Bootstrap) {
    installGlobalBundleLoadHandler(bootstrap);
    delegateControls(root, "click", {
        "[data-page-id]": async (button) => {
            state.activePageID = requiredDataset(button, "pageId");
            clearFileStateCache();
            await persistAndRender();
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
            const setupContext = currentSetupContextRevision();
            state.setupPromptVisible = false;
            state.setupPromptDismissed = true;
            state.activePageID = setupPageID();
            await persistAndRender(bundle);
            if (isBundleTokenCurrent(bundle) && setupContext === currentSetupContextRevision()) await runSetup();
        },
        "[data-setup-prompt-dismiss]": dismissSetupPrompt,
        "[data-open-bundle-workspace]": () => openBundleWorkspace(),
        "[data-load-bundle]": () => loadBundleFromPicker(bootstrap),
        "[data-result-open-setup], [data-open-setup-review]": async (button) => {
            state.activePageID = setupPageID();
            if (button.hasAttribute("data-open-setup-review")) state.setupExpanded = true;
            await persistAndRender();
        },
        "[data-sidebar-toggle]": () => {
            state.isSidebarVisible = !state.isSidebarVisible;
            localStorage.setItem("wgsextractGui.sidebarVisible", state.isSidebarVisible ? "true" : "false");
            scheduleRender();
        },
        "[data-section-toggle]": async (button) => {
            const bundle = captureBundleToken();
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
        "[data-expand-all-sections]": async () => {
            const bundle = captureBundleToken();
            const expanded = Object.fromEntries([...root.querySelectorAll<HTMLElement>("[data-section-toggle]")]
                .map((button) => [requiredDataset(button, "sectionToggle"), true]));
            const save = persistSectionExpansion(expanded, bundle);
            scheduleRender();
            await save;
        },
        "[data-setup-toggle]": (button) => {
            state.setupExpanded = button.getAttribute("aria-expanded") !== "true";
            scheduleRender();
        },
        "[data-retry-source]": (button) => { retryDataSource(requiredDataset(button, "retrySource")); },
        "[data-retry-precheck]": (button) => { retryActionPrecheck(requiredDataset(button, "retryPrecheck")); },
    });
    delegateControls(root, "keydown", {
        "[data-ui-mode]": (button, event) => {
            if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
            event.preventDefault();
            const other = normalizeUIMode(button.dataset.uiMode) === "basic" ? "advanced" : "basic";
            // Focus moves first so rendering restores it on the newly selected mode.
            root.querySelector<HTMLElement>(`[data-ui-mode="${other}"]`)?.focus();
            return selectUIMode(other);
        },
    });
    delegateControls<"change", HTMLSelectElement>(root, "change", {
        "[data-ui-preference]": async (picker) => {
            if (state.savingUIPreference) return;
            state.savingUIPreference = true;
            picker.disabled = true;
            try {
                const { ui } = await api<{ ui: "classic" | "next" }>("/api/ui-preference", { body: { ui: picker.value } });
                if (state.uiPreference !== undefined) state.uiPreference = ui;
            } finally {
                state.savingUIPreference = false;
                scheduleRender();
            }
        },
        "[data-locale-picker]": async (picker) => {
            const bundle = captureBundleToken();
            clearDataSourceCache();
            const useSystemDefault = picker.value === "__system__";
            state.localizationCode = useSystemDefault ? "" : picker.value;
            state.usingSystemDefaultLocale = useSystemDefault;
            await persistBundleState({}, bundle);
            if (!isBundleTokenCurrent(bundle)) return;
            await bootstrap(useSystemDefault ? undefined : picker.value);
        },
        "[data-icon-set-picker]": async (picker) => {
            state.iconSet = normalizeIconSet(picker.value);
            await persistAndRender();
        },
        "[data-color-theme-picker]": async (picker) => {
            state.colorTheme = normalizeColorTheme(picker.value);
            await persistAndRender();
        },
        "[data-web-font-picker]": async (picker) => {
            state.webUIFont = picker.value === "sfPro" ? "sfPro" : "system";
            await persistAndRender();
        },
    });
}

async function switchToNewUI(once: boolean) {
    if (state.uiPreference === undefined || state.savingUIPreference) return;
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
                const { ui } = await api<{ ui: "classic" | "next" }>("/api/ui-preference", { body: { ui: "next" } });
                state.uiPreference = ui;
            } catch {
                state.uiSwitchError = "save";
                return;
            }
        }
        const runIDs = [...runningJobControls].filter(([, run]) => run.canDetach).map(([id]) => id);
        if (runIDs.length) {
            await api("/api/run/detach", { body: { runIDs } });
        }
        if ([...runningJobControls.keys()].some((id) => !runIDs.includes(id))) {
            state.uiSwitchError = "busy";
            return;
        }
        location.replace("/next/");
    } catch {
        state.uiSwitchError = "detach";
    } finally {
        if (state.uiSwitchError) {
            state.savingUIPreference = false;
            scheduleRender();
        }
    }
}

/** Switches between Basic and Advanced and saves the choice, so the app restarts in the same mode. */
async function selectUIMode(value: string) {
    const mode = normalizeUIMode(value);
    if (mode === state.uiMode) return;
    state.uiMode = mode;
    clearFileStateCache();
    applyUIModeTerminalVisibility();
    await persistAndRender();
}

/** Redraws immediately so navigation and mode changes do not stall behind disk writes. */
async function persistAndRender(bundleToken: BundleToken = captureBundleToken()) {
    scheduleRender();
    await persistBundleState({}, bundleToken);
}
