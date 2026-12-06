import { api } from "./api.js";
import { precheckLabels } from "./operations-data.js";
import { captureBundleToken, isBundleTokenCurrent, type BundleToken } from "./operations-state.js";
import { errorMessage } from "./model.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import type { PrecheckResult } from "../../../shared/types.js";

let backgroundPreflight: AbortController | undefined;

export function clearSetupPreflight() {
    backgroundPreflight?.abort();
    backgroundPreflight = undefined;
    state.setupPreflight = null;
    state.setupPreflightError = "";
    state.setupPreflightKey = "";
    state.loadingSetupPreflight = false;
}

export function setupInstallSizeGB() {
    const value = Number(state.manifest?.setup?.initialInstallSizeGB);
    return Number.isFinite(value) && value > 0 ? value : null;
}
export function setupInstallSizePrecheck() {
    const requiredGB = setupInstallSizeGB();
    if (!requiredGB) {
        return null;
    }
    return { diskSpaceGB: String(requiredGB), diskSpacePath: "{{bundleRoot}}" };
}
export function ensureSetupPreflight() {
    const bundle = captureBundleToken();
    if (!isBundleTokenCurrent(bundle)) {
        return null;
    }
    const precheck = setupInstallSizePrecheck();
    if (!precheck) {
        clearSetupPreflight();
        return null;
    }
    const key = JSON.stringify({ precheck, bundleRootPath: state.bundleRootPath });
    if (state.setupPreflightKey !== key) {
        clearSetupPreflight();
        state.setupPreflightKey = key;
    }
    if (state.setupPreflight || state.setupPreflightError || state.loadingSetupPreflight) {
        return state.setupPreflight;
    }
    const request = new AbortController();
    backgroundPreflight = request;
    state.loadingSetupPreflight = true;
    api<PrecheckResult>("/api/precheck", {
        method: "POST",
        bundleGeneration: bundle.bundleGeneration,
        body: { target: { kind: "setup" }, labels: precheckLabels() },
        signal: request.signal,
    })
        .then((result) => {
        if (request.signal.aborted || !isBundleTokenCurrent(bundle)) return;
        state.setupPreflight = result ?? { severity: "info", message: "" };
        state.setupPreflightError = "";
    })
        .catch((error) => {
        if (request.signal.aborted || !isBundleTokenCurrent(bundle)) return;
        state.setupPreflight = null;
        state.setupPreflightError = errorMessage(error);
    })
        .finally(() => {
        if (request.signal.aborted || !isBundleTokenCurrent(bundle)) return;
        backgroundPreflight = undefined;
        state.loadingSetupPreflight = false;
        scheduleRender();
    });
    return null;
}
export async function resolveSetupPreflight(signal: AbortSignal, bundleToken: BundleToken = captureBundleToken()) {
    const precheck = setupInstallSizePrecheck();
    if (!precheck || !isBundleTokenCurrent(bundleToken)) {
        return null;
    }
    try {
        const result = await api<PrecheckResult>("/api/precheck", {
            method: "POST",
            bundleGeneration: bundleToken.bundleGeneration,
            body: { target: { kind: "setup" }, labels: precheckLabels() },
            signal,
        });
        if (signal.aborted || !isBundleTokenCurrent(bundleToken)) return null;
        state.setupPreflight = result;
        state.setupPreflightError = "";
        state.setupPreflightKey = JSON.stringify({ precheck, bundleRootPath: state.bundleRootPath });
        return result;
    }
    catch (error) {
        if (signal.aborted || !isBundleTokenCurrent(bundleToken)) return null;
        state.setupPreflight = null;
        state.setupPreflightError = errorMessage(error);
        return null;
    }
}
