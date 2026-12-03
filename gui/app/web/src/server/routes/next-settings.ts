import { randomUUID } from "node:crypto";
import { loadBundleState } from "../bundle-state.js";
import { loadConfig, saveConfig } from "../config-store.js";
import { HttpError } from "../errors.js";
import { followJob, getJob, startJob } from "../job-server-client.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { readNetworkSettings } from "../network-settings.js";
import { configPath } from "../paths.js";
import { requestObject } from "../request-bodies.js";
import { savedAppUI } from "../ui-preference.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute } from "./json.js";

const editable = ["output_directory", "temp_directory", "keep_awake"] as const;

export function nextSettingsRoutes(context: RequestHandlerContext): PostRoutes {
    function settingsControl() {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        return findConfigEditorControl(context.manifest, "wgs_settings");
    }

    return {
        "/api/next/settings": jsonRoute(context, async () => {
            const control = settingsControl();
            await context.localizedBundleLoader.preloaded?.catch(() => undefined);
            const state = await loadBundleState(context.bundleRoot);
            const config = await loadConfig(control, state.configFilePaths[control.id], context.bundleRoot);
            return {
                path: config.path,
                values: Object.fromEntries(editable.map((key) => [key, config.values[key]])),
                workspace: usersWorkspaceFor(context.bundleRoot),
                bundleWorkspace: context.bundleRoot,
                setup: state.setupRun?.status ?? "not_run",
                setupSizeGB: context.manifest.setup?.initialInstallSizeGB,
                setupRevision: context.setupRevision ?? 0,
                workspaceRevision: context.workspaceMoveRevision,
                appVersion: context.appVersion,
                ui: await savedAppUI(),
                network: await readNetworkSettings(),
            };
        }),
        "/api/next/settings/save": jsonRoute(context, async (body) => {
            const control = settingsControl();
            const values = requestObject(body.values, "values");
            if (Object.entries(values).some(([key, value]) => !editable.some((allowed) => allowed === key)
                || (key === "keep_awake" ? typeof value !== "boolean" : typeof value !== "string"))) {
                throw new HttpError(400, "Invalid settings");
            }
            const state = await loadBundleState(context.bundleRoot);
            const activePath = configPath(control, state.configFilePaths[control.id], context.bundleRoot);
            if (body.path !== activePath) throw new HttpError(409, "The active settings file has changed");
            return saveConfig(control, activePath, values, context.bundleRoot);
        }),
        "/api/next/tools": jsonRoute(context, async () => {
            settingsControl();
            const address = await context.jobServer?.address();
            if (!address) throw new HttpError(503, "CLI runtime is unavailable");
            const started = await startJob(address, address.clientJobIDs ? randomUUID() : null, "deps/list", { network: "off" });
            if (started.kind !== "accepted") throw new HttpError(503, "Could not start the offline tool check");
            const signal = AbortSignal.timeout(45_000);
            await followJob(address, started.job.id, () => {}, signal);
            const job = await getJob(address, started.job.id, signal);
            if (job.status !== "succeeded") throw new HttpError(503, "The offline tool check did not finish");
            return job.result;
        }),
    };
}
