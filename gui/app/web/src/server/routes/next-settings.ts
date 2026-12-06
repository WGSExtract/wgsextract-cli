import { statfs } from "node:fs/promises";
import { hostname } from "node:os";
import path from "node:path";
import { displayWorkspacePath, type WorkspaceRoots } from "../../../../shared/workspace-paths.js";
import { loadBundleState } from "../bundle-state.js";
import { bootstrapConfigFiles } from "../config-bootstrap.js";
import { initialConfigFilePaths, loadConfigAtPath, saveConfigAtPath } from "../config-store.js";
import { HttpError } from "../errors.js";
import { withJobServerRestart } from "../job-admission-gate.js";
import { hasActiveJobs, jobServerVersion } from "../job-server-client.js";
import { isLocalDesktopRequest, requireLocalDesktopRequest } from "../request-guard.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { readNetworkSettings } from "../network-settings.js";
import { changeAllowedRoots, readAllowedRoots } from "../next-allowed-roots.js";
import { nextLocalPath, resolveNextLocalPath } from "../next-local-path.js";
import { configPath } from "../paths.js";
import { requestObject } from "../request-bodies.js";
import { realPathAllowingMissing } from "../settings-lock.js";
import { installedCliVersion } from "../setup-runner.js";
import { savedAppUI } from "../ui-preference.js";
import { usersWorkspaceFor, usersWorkspaceLocationInfo } from "../users-workspace.js";
import { preferredLocales } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext, RequestRoute } from "./context.js";
import { jsonRoute } from "./json.js";
import { nextToolInventory } from "./next-setup.js";
import { withCurrentWorkspace } from "./workspace.js";

const retentionSettings = [
    { id: "server_job_history_min_jobs", value: 100 },
    { id: "server_job_history_max_bytes", value: 64 * 1024 ** 2 },
] as const;
const storageSettings = [
    { id: "working_copies", value: "auto" },
    { id: "working_copy_dir", value: "", kind: "path" },
    { id: "working_copy_max_size", value: 250 },
    { id: "working_copy_idle_hours", value: 24 },
] as const;
const storageTable = Object.fromEntries(storageSettings.map(({ id }) => [id, "storage"]));
const editable = ["output_directory", "temp_directory", "mygenomes_library", "reference_library",
    "reference_genome_library", "log_dir", "atomic_outputs", "keep_awake", "server_max_jobs",
    ...retentionSettings.map(({ id }) => id), ...storageSettings.map(({ id }) => id)] as const;

function desktopValues(values: Readonly<Record<string, unknown>>, roots: WorkspaceRoots) {
    return Object.fromEntries(editable.filter((key) => Object.hasOwn(values, key)).map((key) => {
        const value = values[key];
        return [key, typeof value === "string" ? nextLocalPath(displayWorkspacePath(value, roots)) : value];
    }));
}

export function nextSettingsRoutes(context: RequestHandlerContext): PostRoutes {
    const rootsNeedingRestart = new WeakSet<NonNullable<RequestHandlerContext["jobServer"]>>();
    const rootsRestartFailed = new WeakSet<NonNullable<RequestHandlerContext["jobServer"]>>();

    function settingsControl() {
        if (context.manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        return findConfigEditorControl(context.manifest, "wgs_settings");
    }

    function usesWorkspaceConfig(config: string) {
        return config === path.join(usersWorkspaceFor(context.bundleRoot), "config.toml");
    }

    function workspaceRoots() {
        return { users: usersWorkspaceFor(context.bundleRoot), bundle: context.bundleRoot };
    }

    function folderPermissions(
        roots: string[],
        server: NonNullable<RequestHandlerContext["jobServer"]>,
        restartFailed = false,
    ) {
        const paths = workspaceRoots();
        return {
            allowedRoots: roots,
            allowedRootLabels: roots.map((root) => nextLocalPath(displayWorkspacePath(root, paths))),
            rootsRestartRequired: rootsNeedingRestart.has(server),
            ...(restartFailed ? { rootsRestartFailed: true } : {}),
        };
    }

    async function applyAllowedRoots(
        server: NonNullable<RequestHandlerContext["jobServer"]>,
    ): Promise<"applied" | "deferred" | "failed"> {
        return withJobServerRestart(server, async () => {
            const active = server.activeAddress();
            if (!active) {
                // Stop any stale in-flight startup so the next address() starts with the updated config.
                if (typeof server.stop === "function") {
                    try {
                        await server.stop();
                    } catch {
                        rootsNeedingRestart.add(server);
                        rootsRestartFailed.add(server);
                        return "failed";
                    }
                }
                if (rootsRestartFailed.has(server)) {
                    if (context.jobServer !== server) return "deferred";
                    const replacement = typeof server.address === "function"
                        ? await server.address().catch(() => undefined)
                        : undefined;
                    if (!replacement) {
                        rootsNeedingRestart.add(server);
                        return "failed";
                    }
                    rootsRestartFailed.delete(server);
                }
                rootsNeedingRestart.delete(server);
                return "applied";
            }
            let busy: boolean;
            try {
                busy = await hasActiveJobs(active, AbortSignal.timeout(5_000));
            } catch {
                // Fail closed: do not interrupt a running job server whose idle state cannot be confirmed.
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (busy) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (context.jobServer !== server) return "deferred";
            if (server.activeAddress() !== active && server.activeAddress()) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (typeof server.stop !== "function") {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            try {
                await server.stop(active);
            } catch {
                rootsNeedingRestart.add(server);
                rootsRestartFailed.add(server);
                return "failed";
            }
            if (context.jobServer !== server) return "deferred";
            const replacement = typeof server.address === "function"
                ? await server.address().catch(() => undefined)
                : undefined;
            if (!replacement) {
                rootsNeedingRestart.add(server);
                rootsRestartFailed.add(server);
                return "failed";
            }
            rootsNeedingRestart.delete(server);
            rootsRestartFailed.delete(server);
            return "applied";
        });
    }

    async function activePath() {
        const control = settingsControl();
        const state = await loadBundleState(context.bundleRoot);
        return configPath(control, state.configFilePaths[control.id], context.bundleRoot);
    }

    function controlFor(config: string): ReturnType<typeof settingsControl> {
        const control = settingsControl();
        // The bundle's CLI wrapper launches the scheduler with the users workspace config.
        if (!context.jobServer || !usesWorkspaceConfig(config)) return control;
        return { ...control, settings: [...control.settings ?? [], { id: "server_max_jobs", value: 1 }, ...retentionSettings, ...storageSettings] };
    }

    async function checkedTarget(body: Readonly<Record<string, unknown>>) {
        const path = await activePath();
        const target = await realPathAllowingMissing(path);
        const stale = () => new HttpError(409, "The active settings file has changed");
        if (body.path !== path || body.target !== target) throw stale();
        return {
            path, target,
            check: async (lockedTarget: string) => {
                if (lockedTarget !== target || await activePath() !== path || await realPathAllowingMissing(path) !== target) throw stale();
            },
        };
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
        "/api/next/settings": withSettingsReady(jsonRoute(context, async (_body, request) => {
            const control = settingsControl();
            const state = await loadBundleState(context.bundleRoot);
            const path = configPath(control, state.configFilePaths[control.id], context.bundleRoot);
            const target = await realPathAllowingMissing(path);
            const config = await loadConfigAtPath(controlFor(path), target, storageTable);
            const roots = workspaceRoots();
            const space = await statfs(roots.users).catch(() => undefined);
            const location = await usersWorkspaceLocationInfo(context.manifest, roots.users);
            const labels = (await context.localizedBundleLoader.load(
                context.defaultLocale, preferredLocales(request.headers["accept-language"]),
            )).labels;
            return {
                path,
                target,
                displayPath: nextLocalPath(displayWorkspacePath(path, roots)),
                values: desktopValues(config.values, roots),
                workspace: roots.users,
                workspaceLabel: nextLocalPath(roots.users),
                workspaceFreeBytes: space && space.bsize * space.bavail,
                workspaceDefault: location && !location.usingDefault ? nextLocalPath(location.defaultRoot) : undefined,
                bundleWorkspace: roots.bundle,
                workingCopyLabels: labels?.workingCopyStrings,
                setupLabels: labels?.nextSetupStrings,
                parityLabels: labels?.nextSettingsStrings,
                ...(context.jobServer && usesWorkspaceConfig(path) ? {
                    ...folderPermissions(await readAllowedRoots(target), context.jobServer),
                    jobHistoryLabels: labels ? labels.jobHistoryStrings : undefined,
                } : {}),
                workspaceRevision: context.workspaceMoveRevision,
                setupRevision: context.setupRevision ?? 0,
                appVersion: nonEmptyVersion(context.appVersion),
                ...(context.appVersionDev ? { appVersionDev: true } : {}),
                bundleVersion: nonEmptyVersion(context.manifest.version),
                cliVersion: await localCliVersion(context),
                hostName: hostname(),
                remote: !isLocalDesktopRequest(request),
                ui: await savedAppUI(),
                colorTheme: state.colorTheme,
                dismissedJobIDs: state.dismissedJobIDs,
                network: await readNetworkSettings(),
            };
        })),
        "/api/next/settings/save": withSettingsReady(jsonRoute(context, async (body, request) => {
            const values = requestObject(body.values, "values");
            if (["output_directory", "mygenomes_library", "reference_library", "reference_genome_library"]
                .some((key) => Object.hasOwn(values, key))) requireLocalDesktopRequest(request);
            const { path, target, check } = await checkedTarget(body);
            const nextControl = controlFor(path);
            const expected = body.expected === undefined ? undefined : requestObject(body.expected, "expected");
            if (Object.entries(values).some(([key, value]) => !editable.some((allowed) => allowed === key)
                || !nextControl.settings?.some((setting) => (setting.key ?? setting.id) === key)
                || !validValue(key, value))) {
                throw new HttpError(400, "Invalid settings");
            }
            if (Object.keys(values).length) {
                const resolved = Object.fromEntries(Object.entries(values)
                    .map(([key, value]) => [key, typeof value === "string" ? resolveNextLocalPath(value) : value]));
                await saveConfigAtPath(nextControl, path, resolved, context.bundleRoot, async (lockedTarget) => {
                    await check(lockedTarget);
                    if (!expected) return;
                    const current = desktopValues((await loadConfigAtPath(nextControl, lockedTarget, storageTable)).values, workspaceRoots());
                    if (Object.entries(expected).some(([key, value]) => !Object.hasOwn(values, key) || current[key] !== value)) {
                        throw new HttpError(409, "workspaceMoveStale");
                    }
                }, storageTable);
            }
            const config = await loadConfigAtPath(nextControl, target, storageTable);
            return { values: desktopValues(config.values, workspaceRoots()) };
        })),
        "/api/next/settings/allowed-roots": withSettingsReady(jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const { path, target, check } = await checkedTarget(body);
            const server = context.jobServer;
            if (!server || !usesWorkspaceConfig(path)) throw new HttpError(409, "allowedRootsUnavailable");
            if (body.action === "apply") {
                const roots = await readAllowedRoots(target);
                const outcome = rootsNeedingRestart.has(server) ? await applyAllowedRoots(server) : "applied";
                return folderPermissions(roots, server, outcome === "failed");
            }
            const { roots, changed } = await changeAllowedRoots(path, body.expected, body.action, body.folder, check);
            const outcome = changed || rootsNeedingRestart.has(server) ? await applyAllowedRoots(server) : "applied";
            return folderPermissions(roots, server, outcome === "failed");
        })),
        "/api/next/tools": jsonRoute(context, async (body) => {
            settingsControl();
            return nextToolInventory(context, body.diagnostics === true);
        }),
    };
}

function nonEmptyVersion(value: unknown): string | undefined {
    return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

async function localCliVersion(context: RequestHandlerContext): Promise<string | undefined> {
    const active = context.jobServer?.activeAddress();
    if (active) {
        const live = await jobServerVersion(active, AbortSignal.timeout(1_500)).catch(() => undefined);
        if (live) return live;
    }
    return installedCliVersion(context.manifest, context.bundleRoot);
}

function validValue(key: string, value: unknown) {
    if (key === "keep_awake" || key === "atomic_outputs") return typeof value === "boolean";
    if (key === "server_max_jobs") return typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
    if (retentionSettings.some(({ id }) => id === key)) {
        return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
    }
    if (key === "working_copies") return value === "auto" || value === "always" || value === "never";
    if (key === "working_copy_dir") return typeof value === "string" && !value.includes("\0");
    if (key === "working_copy_max_size" || key === "working_copy_idle_hours") {
        return typeof value === "number" && Number.isFinite(value) && value >= 0;
    }
    return typeof value === "string" && !value.includes("\0");
}
