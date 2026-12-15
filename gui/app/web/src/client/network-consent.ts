import { effectiveNetworkMode, type NetworkSettings } from "../../../shared/network-settings.js";
import { api } from "./api.js";
import { escapeHTML } from "./dom.js";
import { formatLabel } from "./model.js";
import { state } from "./state.js";
import { scheduleRender } from "./rerender.js";

export function showNetworkConsent(onChoice: (acceptedHere: boolean) => void) {
    if (document.querySelector("[data-network-consent]")) return;
    const { labels } = state;
    const size = state.manifest?.setup?.initialInstallSizeGB;
    const sizeMessage = size && labels.setupInitialInstallSizeFormat
        ? formatLabel(labels.setupInitialInstallSizeFormat, { size: String(size) })
        : "";
    const dialog = document.createElement("dialog");
    dialog.className = "network-consent-dialog";
    dialog.dataset.networkConsent = "";
    dialog.setAttribute("aria-labelledby", "network-consent-title");
    dialog.setAttribute("aria-describedby", `network-consent-detail${sizeMessage ? " network-consent-size" : ""}`);
    dialog.innerHTML = `
      <h2 id="network-consent-title">${escapeHTML(labels.networkTitle ?? "")}</h2>
      <p id="network-consent-detail">${escapeHTML(labels.networkConsentQuestion ?? "")} ${escapeHTML(labels.networkConsentDetail ?? "")}</p>
      ${sizeMessage ? `<p id="network-consent-size">${escapeHTML(sizeMessage)}</p>` : ""}
      <p class="inline-error" role="alert" hidden></p>
      <form class="modal-actions" method="dialog">
        <button class="secondary-button" value="deferred">${escapeHTML(labels.networkNotNow ?? "")}</button>
        <button class="action-button primary" value="accepted" autofocus>${escapeHTML(labels.setupStepOkTitle ?? "OK")}</button>
      </form>`;
    const buttons = [...dialog.querySelectorAll("button")];
    const error = dialog.querySelector<HTMLElement>("[role=alert]");
    let saving = false;
    async function choose(consent: "accepted" | "deferred") {
        if (saving) return;
        saving = true;
        settingsGeneration += 1;
        dialog.setAttribute("aria-busy", "true");
        buttons.forEach((button) => { button.disabled = true; });
        let recordedChoice: boolean;
        try {
            const result = await api<NetworkSettings & { recordedChoice: boolean }>("/api/network-settings", { body: { consent } });
            state.networkSettings = result;
            recordedChoice = result.recordedChoice;
        } catch {
            saving = false;
            dialog.removeAttribute("aria-busy");
            buttons.forEach((button) => { button.disabled = false; });
            buttons.find((button) => button.value === consent)?.focus();
            if (error) {
                error.textContent = labels.networkSaveError ?? "";
                error.hidden = false;
            }
            return;
        }
        dialog.close();
        dialog.remove();
        onChoice(recordedChoice && consent === "accepted");
    }
    dialog.addEventListener("submit", (event) => {
        event.preventDefault();
        void choose(event.submitter instanceof HTMLButtonElement && event.submitter.value === "accepted" ? "accepted" : "deferred");
    });
    dialog.addEventListener("cancel", (event) => {
        event.preventDefault();
        void choose("deferred");
    });
    document.body.append(dialog);
    dialog.showModal();
}

export async function confirmSetupDownload(signal: AbortSignal) {
    if (signal.aborted) return false;
    const { labels } = state;
    const dialog = document.createElement("dialog");
    dialog.className = "network-consent-dialog";
    dialog.dataset.setupDownloadConfirmation = "";
    dialog.setAttribute("aria-labelledby", "setup-download-confirmation-title");
    dialog.setAttribute("aria-describedby", "setup-download-confirmation-message");
    dialog.innerHTML = `
      <h2 id="setup-download-confirmation-title">${escapeHTML(labels.setupTitle)}</h2>
      <p id="setup-download-confirmation-message">${escapeHTML(labels.networkConfirmSetup)}</p>
      <form class="modal-actions" method="dialog">
        <button class="secondary-button" value="cancel" autofocus>${escapeHTML(labels.networkNotNow)}</button>
        <button class="action-button primary" value="run">${escapeHTML(labels.setupRunButtonTitle)}</button>
      </form>`;
    document.body.append(dialog);
    const cancel = () => dialog.close("cancel");
    try {
        dialog.showModal();
        signal.addEventListener("abort", cancel, { once: true });
        await new Promise<void>((resolve) => dialog.addEventListener("close", () => resolve(), { once: true }));
        return !signal.aborted && dialog.returnValue === "run";
    } finally {
        signal.removeEventListener("abort", cancel);
        dialog.remove();
    }
}

let savingSettings = false;
let settingsVisible = false;
let settingsGeneration = 0;
export async function fetchNetworkSettings(signal?: AbortSignal) {
    return api<NetworkSettings>("/api/network-settings", signal ? { signal } : {});
}

async function refreshConnectionCost() {
    const previous = state.networkSettings;
    const generation = ++settingsGeneration;
    const fresh = await fetchNetworkSettings().catch(() => undefined);
    if (!fresh || savingSettings || generation !== settingsGeneration || state.networkSettings !== previous) return;
    if (fresh.detectedCost !== previous.detectedCost || fresh.mode !== previous.mode || fresh.consent !== previous.consent ||
        fresh.allowUpdateChecks !== previous.allowUpdateChecks) {
        state.networkSettings = fresh;
        scheduleRender();
    }
}

function refreshVisibleSettings() {
    if (settingsVisible) void refreshConnectionCost();
}

type NetworkInput = HTMLSelectElement | HTMLInputElement;
const networkInputSelector = "[data-network-setting]";

/** Allow check for updates is greyed out while Network mode is Off, which blocks every check. */
function inputLocked(input: NetworkInput) {
    return savingSettings || (input.dataset.networkSetting === "allowUpdateChecks" && effectiveNetworkMode(state.networkSettings) === "off");
}

export function syncNetworkSettingsControls(root: HTMLElement) {
    const inputs = root.querySelectorAll<NetworkInput>(networkInputSelector);
    if (inputs.length > 0 && !settingsVisible) void refreshConnectionCost();
    settingsVisible = inputs.length > 0;
    inputs.forEach((input) => { input.disabled = inputLocked(input); });
}

export function bindNetworkSettings(root: HTMLElement) {
    window.addEventListener("focus", refreshVisibleSettings);
    window.addEventListener("online", refreshVisibleSettings);
    window.addEventListener("offline", refreshVisibleSettings);
    root.addEventListener("change", async (event) => {
        const input = event.target;
        if (!(input instanceof HTMLInputElement || input instanceof HTMLSelectElement) || !input.matches(networkInputSelector) || inputLocked(input)) return;
        const key = input.dataset.networkSetting;
        if (key !== "mode" && key !== "allowUpdateChecks") return;
        savingSettings = true;
        settingsGeneration += 1;
        syncNetworkSettingsControls(root);
        const value = input instanceof HTMLInputElement ? input.checked : input.value;
        try {
            state.networkSettings = await api<NetworkSettings>("/api/network-settings", { body: { [key]: value } });
            scheduleRender();
        } catch {
            if (input instanceof HTMLInputElement) input.checked = state.networkSettings.allowUpdateChecks;
            else input.value = state.networkSettings.mode;
            const error = root.querySelector<HTMLElement>("[data-network-settings-error]");
            if (error) {
                error.textContent = state.labels.networkSaveError ?? "";
                error.hidden = false;
            }
        } finally {
            savingSettings = false;
            syncNetworkSettingsControls(root);
        }
    });
}
