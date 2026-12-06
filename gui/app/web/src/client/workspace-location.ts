import { apiStream, api } from "./api.js";
import { errorMessage } from "./model.js";
import { blockSetupDuringContextChange } from "./operations-setup.js";
import { captureBundleToken, isBundleTokenCurrent, type BundleToken } from "./operations-state.js";
import { formatLinkedMoveFolder } from "../../../shared/workspace-move-message.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import type { PathPickResponse } from "../../../shared/types.js";
import { createModalFocusBinder } from "./modal-focus.js";
import { delegateControls } from "./delegated-controls.js";

const bindSettingMoveFocus = createModalFocusBinder("[data-setting-move-dialog]", "[data-workspace-location-confirm]", false);

function cancelSettingMove() {
    if (state.workspaceMove?.remainingSource) {
        window.location.reload();
        return;
    }
    if (state.workspaceMove?.running) {
        return;
    }
    state.workspaceMove = null;
    saveSettingOnly = null;
    scheduleRender();
}

type WorkspaceMoveEvent =
    | { type: "progress"; percent: number }
    | { type: "complete"; remainingSource?: string }
    | { type: "error"; error: string; linkedFolder?: { link: string; target: string | null } };

/** What the setting-only button does: save the new folder without moving what is in the old one. */
let saveSettingOnly: (() => Promise<void>) | null = null;

export function resetWorkspaceLocationState() {
    state.workspaceMove = null;
    state.workspaceLocationDraft = null;
    saveSettingOnly = null;
}

export function bindWorkspaceLocationControls(app: HTMLElement) {
    delegateControls<"change", HTMLInputElement>(app, "change", {
        "input[data-workspace-location-input]": (input) => {
            if (!isBundleTokenCurrent(captureBundleToken())) return;
            state.workspaceLocationDraft = input.value.trim();
            scheduleRender();
        },
    });
    delegateControls(app, "click", {
        "[data-workspace-location-choose]": () => chooseWorkspaceLocation(),
        "[data-workspace-location-move]": () => askToMoveWorkspace(state.workspaceLocationDraft ?? ""),
        "[data-workspace-location-reset]": () => askToMoveWorkspace(null),
    });
}

export function bindWorkspaceLocationDialog(app: HTMLElement) {
    app.querySelectorAll("[data-workspace-location-cancel]").forEach((button) => button.addEventListener("click", () => {
        cancelSettingMove();
    }));
    app.querySelectorAll("[data-workspace-location-confirm]").forEach((button) => button.addEventListener("click", async () => {
        await moveWorkspace();
    }));
    app.querySelector("[data-workspace-location-setting-only]")?.addEventListener("click", async () => {
        if (!isBundleTokenCurrent(captureBundleToken())) return;
        const save = saveSettingOnly;
        state.workspaceMove = null;
        saveSettingOnly = null;
        scheduleRender();
        await save?.();
    });
    bindSettingMoveFocus(app, cancelSettingMove);
}

async function chooseWorkspaceLocation() {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    const location = state.workspaceLocation;
    try {
        const result = await api<PathPickResponse>("/api/path/pick", {
            method: "POST",
            bundleGeneration: bundle.bundleGeneration,
            body: {
                kind: "directory",
                title: state.labels.workspaceLocationFolderLabel,
                defaultPath: state.workspaceLocationDraft || location?.workspaceRoot || location?.defaultRoot || "",
            },
        });
        if (!isBundleTokenCurrent(bundle)) {
            return;
        }
        if (!result.cancelled && result.path) {
            state.workspaceLocationDraft = result.path;
            scheduleRender();
        }
    }
    catch (error) {
        if (isBundleTokenCurrent(bundle)) {
            reportFailure(errorMessage(error));
        }
    }
}

function askToMoveWorkspace(folder: string | null) {
    if (folder !== "" && !moveInProgress() && isBundleTokenCurrent(captureBundleToken())) {
        state.workspaceMove = { folder, running: false, percent: 0 };
        scheduleRender();
    }
}

/**
 * Asks whether to move what is in a path setting's folder (`from`) to the one the user just picked; until they
 * answer, the setting keeps its value. `save` saves the new folder alone.
 */
export function askToMoveSettingFolder(
    controlID: string,
    key: string,
    from: string,
    folder: string,
    save: () => Promise<void>,
    bundleToken: BundleToken = captureBundleToken(),
) {
    if (moveInProgress() || !isBundleTokenCurrent(bundleToken)) return;
    state.workspaceMove = { folder, setting: { controlID, key, from }, running: false, percent: 0 };
    saveSettingOnly = async () => {
        if (!isBundleTokenCurrent(bundleToken)) return;
        await save();
    };
    scheduleRender();
}

function moveInProgress() {
    return state.workspaceMove?.running || state.workspaceMove?.remainingSource;
}

async function moveWorkspace() {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return;
    }
    const move = state.workspaceMove;
    if (!move) {
        return;
    }
    if (move.remainingSource) {
        window.location.reload();
        return;
    }
    if (move.running) return;
    move.running = true;
    scheduleRender();
    let failure: string | null = null;
    const body = move.setting ? { folder: move.folder, controlID: move.setting.controlID, key: move.setting.key } : { folder: move.folder };
    const unblockSetup = blockSetupDuringContextChange();
    try {
        // The server can reject a busy workspace without making the modal wait behind running jobs.
        await apiStream<WorkspaceMoveEvent>("/api/workspace-location/move", body, (event) => {
            if (!isBundleTokenCurrent(bundle)) {
                return;
            }
            if (event.type === "progress") {
                move.percent = event.percent;
                scheduleRender();
            }
            else if (event.type === "error") {
                failure = event.linkedFolder ? formatLinkedMoveFolder(
                    event.linkedFolder, state.labels.workspaceLocationLinkedFolderFormat, state.labels.workspaceLocationLinkTargetUnavailable,
                ) : event.error;
            }
            else if (event.type === "complete" && event.remainingSource) {
                move.remainingSource = event.remainingSource;
            }
        }, { label: "Workspace move", useReservedConnection: true, bundleGeneration: bundle.bundleGeneration });
        if (!isBundleTokenCurrent(bundle)) {
            return;
        }
        // Everything the page holds (paths, settings, setup status) came from the old location.
        if (move.remainingSource) {
            move.running = false;
            scheduleRender();
        } else {
            window.location.reload();
        }
    }
    catch (error) {
        if (!isBundleTokenCurrent(bundle)) {
            return;
        }
        state.workspaceMove = null;
        saveSettingOnly = null;
        reportFailure(errorMessage(failure ?? error));
    }
    finally {
        unblockSetup();
    }
}

function reportFailure(message: string) {
    appendTerminal("error", state.labels.workspaceLocationTitle, message);
    state.isTerminalVisible = true;
    scheduleRender();
}
