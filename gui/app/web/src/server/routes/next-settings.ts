import { randomUUID } from "node:crypto";
import { loadBundleState } from "../bundle-state.js";
import { bootstrapConfigFiles } from "../config-bootstrap.js";
import { initialConfigFilePaths, loadConfigAtPath, saveConfigAtPath } from "../config-store.js";
import { HttpError } from "../errors.js";
import { followJob, getJob, startJob } from "../job-server-client.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { readNetworkSettings } from "../network-settings.js";
import { configPath } from "../paths.js";
import { requestObject } from "../request-bodies.js";
import { realPathAllowingMissing } from "../settings-lock.js";
import { savedAppUI } from "../ui-preference.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import type { PostRoutes, RequestHandlerContext, RequestRoute } from "./context.js";
import { jsonRoute } from "./json.js";
import { withCurrentWorkspace } from "./workspace.js";

const editable = ["output_directory", "temp_directory", "keep_awake"] as const;

function desktopValues(values: Readonly<Record<string, unknown>>) {
    return Object.fromEntries(editable.map((key) => [key, values[key]]));
}

export function nextSettingsRoutes(context: RequestHandlerContext): PostRoutes {
    function settingsControl() {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        return findConfigEditorControl(context.manifest, "wgs_settings");
    }

    function withSettingsReady(route: RequestRoute): RequestRoute {
        return async (request, response) => {
            settingsControl();
            const { bundleRoot, manifest, setupRevision, localizedBundleLoader } = context;
            // Moving an old config needs the exclusive workspace lease, before the route takes a read lease.
            if (localizedBundleLoader.preloaded) await localizedBundleLoader.preloaded;
            else {
                const state = await loadBundleState(bundleRoot);
                await bootstrapConfigFiles(manifest, bundleRoot, initialConfigFilePaths(manifest, state, bundleRoot));
            }
            await withCurrentWorkspace(context, async () => {
                if (context.setupRevision !== setupRevision) throw new HttpError(409, "setupBundleChanged");
                await route(request, response);
            }, request);
        };
    }

    return {
        "/api/next/settings": withSettingsReady(jsonRoute(context, async () => {
            const control = settingsControl();
            const state = await loadBundleState(context.bundleRoot);
            const path = configPath(control, state.configFilePaths[control.id], context.bundleRoot);
            const target = await realPathAllowingMissing(path);
            const config = await loadConfigAtPath(control, target);
            return {
                path,
                target,
                values: desktopValues(config.values),
                workspace: usersWorkspaceFor(context.bundleRoot),
                bundleWorkspace: context.bundleRoot,
                setup: state.setupRun?.status ?? "not_run",
                setupSizeGB: context.manifest.setup?.initialInstallSizeGB,
                setupRevision: context.setupRevision ?? 0,
                workspaceRevision: context.workspaceMoveRevision,
                appVersion: context.appVersion,
                ui: await savedAppUI(),
                colorTheme: state.colorTheme,
                network: await readNetworkSettings(),
            };
        })),
        "/api/next/settings/save": withSettingsReady(jsonRoute(context, async (body) => {
            const control = settingsControl();
            const values = requestObject(body.values, "values");
            if (Object.entries(values).some(([key, value]) => !editable.some((allowed) => allowed === key)
                || (key === "keep_awake" ? typeof value !== "boolean" : typeof value !== "string"))) {
                throw new HttpError(400, "Invalid settings");
            }
            const activePath = async () => {
                const state = await loadBundleState(context.bundleRoot);
                return configPath(control, state.configFilePaths[control.id], context.bundleRoot);
            };
            const path = await activePath();
            const target = await realPathAllowingMissing(path);
            const stale = () => new HttpError(409, "The active settings file has changed");
            if (body.path !== path || body.target !== target) throw stale();
            if (Object.keys(values).length) {
                await saveConfigAtPath(control, path, values, context.bundleRoot, async (lockedTarget) => {
                    if (lockedTarget !== target || await activePath() !== path || await realPathAllowingMissing(path) !== target) throw stale();
                });
            }
            const config = await loadConfigAtPath(control, target);
            return { values: desktopValues(config.values) };
        })),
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
