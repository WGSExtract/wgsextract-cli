import type { IncomingMessage } from "node:http";
import { statfs } from "node:fs/promises";
import { hostname } from "node:os";
import path from "node:path";
import { displayWorkspacePath, type WorkspaceRoots } from "../../../../shared/workspace-paths.js";
import { defaultPolicy } from "../../../../shared/policy.js";
import { readAllowRemovals } from "../allow-removals.js";
import { loadBundleState } from "../bundle-state.js";
import { bootstrapConfigFiles } from "../config-bootstrap.js";
import { initialConfigFilePaths, loadConfigAtPath, saveConfigAtPath } from "../config-store.js";
import { HttpError } from "../errors.js";
import { waitForJobResultReaders, withJobServerRestart } from "../job-admission-gate.js";
import { hasActiveJobs, jobServerVersion } from "../job-server-client.js";
import type { RemoteSessionSummary } from "../remote-access.js";
import { isLocalDesktopRequest, remoteAccessSuppressedError, requireLocalDesktopRequest } from "../request-guard.js";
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
import { captureBundleSnapshot, preferredLocales } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext, RequestRoute } from "./context.js";
import { jsonRoute, readBody } from "./json.js";
import { streamNDJSON } from "../ndjson.js";
import { nextToolInventory } from "./next-setup.js";
import { isRemoteAccessSuppressed } from "./remote-access.js";
import { withCurrentWorkspace } from "./workspace.js";

const policySnapshot = defaultPolicy();
const retentionSettings = [
    { id: "server_job_history_min_jobs", value: policySnapshot.limits.jobs.history_min_jobs },
    { id: "server_job_history_max_bytes", value: policySnapshot.limits.jobs.history_max_bytes },
] as const;
const storageSettings = [
    { id: "working_copies", value: "auto" },
    { id: "working_copy_dir", value: "", kind: "path" },
    { id: "working_copy_max_size", value: policySnapshot.limits.storage.working_copy_max_size_gib },
    { id: "working_copy_idle_hours", value: policySnapshot.limits.storage.working_copy_idle_hours },
] as const;
const serverSettings = [
    { id: "allow_removals", value: false, kind: "toggle" },
] as const;
const settingTables = {
    ...Object.fromEntries(storageSettings.map(({ id }) => [id, "storage"])),
    ...Object.fromEntries(serverSettings.map(({ id }) => [id, "server"])),
};
const editable = ["output_directory", "temp_directory", "mygenomes_library", "reference_library",
    "reference_genome_library", "log_dir", "atomic_outputs", "keep_awake", "server_max_jobs",
    ...retentionSettings.map(({ id }) => id), ...storageSettings.map(({ id }) => id),
    ...serverSettings.map(({ id }) => id)] as const;

function desktopValues(values: Readonly<Record<string, unknown>>, roots: WorkspaceRoots) {
    return Object.fromEntries(editable.filter((key) => Object.hasOwn(values, key)).map((key) => {
        const value = values[key];
        return [key, typeof value === "string" ? nextLocalPath(displayWorkspacePath(value, roots)) : value];
    }));
}

export function nextSettingsRoutes(
    context: RequestHandlerContext,
    getRemoteSession?: (request: IncomingMessage) => RemoteSessionSummary | undefined,
): PostRoutes {
    const rootsNeedingRestart = new WeakSet<NonNullable<RequestHandlerContext["jobServer"]>>();
    const rootsRestartFailed = new WeakSet<NonNullable<RequestHandlerContext["jobServer"]>>();
    const removalsNeedingRestart = new WeakSet<NonNullable<RequestHandlerContext["jobServer"]>>();

    function settingsControl(manifest = context.manifest) {
        if (manifest.id !== "wgs-extract") throw new HttpError(404, "Not found");
        return findConfigEditorControl(manifest, "wgs_settings");
    }

    function usesWorkspaceConfig(config: string, bundleRoot = context.bundleRoot) {
        return config === path.join(usersWorkspaceFor(bundleRoot), "config.toml");
    }

    function workspaceRoots(bundleRoot = context.bundleRoot) {
        return { users: usersWorkspaceFor(bundleRoot), bundle: bundleRoot };
    }

    function folderPermissions(
        roots: string[],
        allowRemovals: unknown,
        server: NonNullable<RequestHandlerContext["jobServer"]>,
        bundleRoot = context.bundleRoot,
        restartFailed = false,
    ) {
        const paths = workspaceRoots(bundleRoot);
        return {
            allowedRoots: roots,
            allowedRootLabels: roots.map((root) => nextLocalPath(displayWorkspacePath(root, paths))),
            rootsRestartRequired: rootsNeedingRestart.has(server),
            removalsRestartRequired: removalsRestartRequired(allowRemovals, server),
            ...(restartFailed ? { rootsRestartFailed: true } : {}),
        };
    }

    function removalsRestartRequired(allowRemovals: unknown, server: NonNullable<RequestHandlerContext["jobServer"]>) {
        const desired = allowRemovals === true;
        const active = server.activeAddress();
        if (active) return (active.destructiveAllowed === true) !== desired;
        return removalsNeedingRestart.has(server);
    }

    async function applyAllowedRoots(
        server: NonNullable<RequestHandlerContext["jobServer"]>,
        captured: ReturnType<typeof captureBundleSnapshot>,
        target: string,
    ): Promise<"applied" | "deferred" | "failed"> {
        const isCurrent = () =>
            context.jobServer === server &&
            !context.setupContextChanging &&
            context.bundleRoot === captured.bundleRoot &&
            (context.setupRevision ?? 0) === captured.setupRevision &&
            (context.bundleGeneration ?? 0) === captured.bundleGeneration;
        return withJobServerRestart(server, async () => {
            if (!isCurrent()) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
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
                    if (!isCurrent()) return "deferred";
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
                removalsNeedingRestart.delete(server);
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
            // A job that just finished may still have a caller reading its result from this server.
            if (!await waitForJobResultReaders(server, active)) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (!isCurrent()) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (server.activeAddress() !== active && server.activeAddress()) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            if (typeof server.stop !== "function") {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            const keepPendingRemovals = async () => {
                if ((active.destructiveAllowed === true) !== (await readAllowRemovals(target))) {
                    removalsNeedingRestart.add(server);
                }
            };
            await keepPendingRemovals();
            if (!isCurrent() || (server.activeAddress() !== active && server.activeAddress())) {
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            try {
                await server.stop(active);
            } catch {
                await keepPendingRemovals();
                rootsNeedingRestart.add(server);
                rootsRestartFailed.add(server);
                return "failed";
            }
            if (!isCurrent()) {
                await keepPendingRemovals();
                rootsNeedingRestart.add(server);
                return "deferred";
            }
            const replacement = typeof server.address === "function"
                ? await server.address().catch(() => undefined)
                : undefined;
            if (!replacement) {
                await keepPendingRemovals();
                rootsNeedingRestart.add(server);
                rootsRestartFailed.add(server);
                return "failed";
            }
            rootsNeedingRestart.delete(server);
            rootsRestartFailed.delete(server);
            removalsNeedingRestart.delete(server);
            return "applied";
        });
    }

    async function activePath(manifest = context.manifest, bundleRoot = context.bundleRoot) {
        const control = settingsControl(manifest);
        const state = await loadBundleState(bundleRoot);
        return configPath(control, state.configFilePaths[control.id], bundleRoot);
    }

    function controlFor(
        config: string,
        manifest = context.manifest,
        bundleRoot = context.bundleRoot,
        jobServer = context.jobServer,
    ): ReturnType<typeof settingsControl> {
        const control = settingsControl(manifest);
        // The bundle's CLI wrapper launches the scheduler with the users workspace config.
        if (!jobServer || !usesWorkspaceConfig(config, bundleRoot)) return control;
        return { ...control, settings: [...control.settings ?? [], { id: "server_max_jobs", value: 1 }, ...retentionSettings, ...storageSettings, ...serverSettings] };
    }

    async function checkedTarget(body: Readonly<Record<string, unknown>>) {
        const captured = captureBundleSnapshot(context);
        captured.assertCurrent();
        const path = await activePath(captured.manifest, captured.bundleRoot);
        const target = await realPathAllowingMissing(path);
        const stale = () => new HttpError(409, "The active settings file has changed");
        captured.assertCurrent();
        if (body.path !== path || body.target !== target) throw stale();
        return {
            path, target, captured,
            check: async (lockedTarget: string) => {
                captured.assertCurrent();
                if (lockedTarget !== target || await activePath(captured.manifest, captured.bundleRoot) !== path || await realPathAllowingMissing(path) !== target) throw stale();
                captured.assertCurrent();
            },
        };
    }

    function withSettingsReady(route: RequestRoute): RequestRoute {
        return async (request, response) => {
            settingsControl();
            const captured = captureBundleSnapshot(context);
            // Moving an old config needs the exclusive workspace lease, before the route takes a read lease.
            if (captured.localizedBundleLoader.preloaded) await captured.localizedBundleLoader.preloaded;
            else {
                const state = await loadBundleState(captured.bundleRoot);
                await bootstrapConfigFiles(captured.manifest, captured.bundleRoot, initialConfigFilePaths(captured.manifest, state, captured.bundleRoot));
            }
            await withCurrentWorkspace(context, async () => {
                captured.assertCurrent();
                await route(request, response);
            }, request);
        };
    }

    return {
        "/api/next/settings": withSettingsReady(jsonRoute(context, async (_body, request) => {
            const captured = captureBundleSnapshot(context);
            captured.assertCurrent();
            const remoteSession = getRemoteSession?.(request);
            if (remoteSession) {
                const labels = (await captured.localizedBundleLoader.load(
                    context.defaultLocale, preferredLocales(request.headers["accept-language"]),
                )).labels;
                const cliVersion = await localCliVersion(captured);
                captured.assertCurrent();
                if (isRemoteAccessSuppressed(context)) {
                    throw remoteAccessSuppressedError();
                }
                return {
                    path: "",
                    target: "",
                    values: { keep_awake: false },
                    workspace: "",
                    bundleWorkspace: "",
                    workingCopyLabels: labels?.workingCopyStrings,
                    appVersion: nonEmptyVersion(context.appVersion),
                    ...(context.appVersionDev ? { appVersionDev: true } : {}),
                    bundleVersion: nonEmptyVersion(captured.manifest.version),
                    cliVersion,
                    hostName: hostname(),
                    remote: true,
                    remoteSession,
                    ui: "next" as const,
                    network: {
                        consent: "deferred" as const,
                        mode: policySnapshot.privacy_redaction.remote_session.redacted_settings_network_mode,
                        detectedCost: "unknown" as const,
                        allowUpdateChecks: false,
                    },
                };
            }
            const control = settingsControl(captured.manifest);
            const state = await loadBundleState(captured.bundleRoot);
            const configFilePath = configPath(control, state.configFilePaths[control.id], captured.bundleRoot);
            const target = await realPathAllowingMissing(configFilePath);
            const config = await loadConfigAtPath(
                controlFor(configFilePath, captured.manifest, captured.bundleRoot, captured.jobServer),
                target,
                settingTables,
            );
            const roots = workspaceRoots(captured.bundleRoot);
            const space = await statfs(roots.users).catch(() => undefined);
            const location = await usersWorkspaceLocationInfo(captured.manifest, roots.users);
            const labels = (await captured.localizedBundleLoader.load(
                context.defaultLocale, preferredLocales(request.headers["accept-language"]),
            )).labels;
            const permissions = captured.jobServer && usesWorkspaceConfig(configFilePath, captured.bundleRoot) ? {
                ...folderPermissions(
                    await readAllowedRoots(target),
                    config.values.allow_removals,
                    captured.jobServer,
                    captured.bundleRoot,
                ),
                jobHistoryLabels: labels ? labels.jobHistoryStrings : undefined,
            } : {};
            const ui = await savedAppUI();
            const network = await readNetworkSettings();
            const cliVersion = await localCliVersion(captured);
            captured.assertCurrent();
            return {
                path: configFilePath,
                target,
                displayPath: nextLocalPath(displayWorkspacePath(configFilePath, roots)),
                values: desktopValues(config.values, roots),
                workspace: roots.users,
                workspaceLabel: nextLocalPath(roots.users),
                workspaceFreeBytes: space && space.bsize * space.bavail,
                workspaceDefault: location && !location.usingDefault ? nextLocalPath(location.defaultRoot) : undefined,
                bundleWorkspace: roots.bundle,
                workingCopyLabels: labels?.workingCopyStrings,
                setupLabels: labels?.nextSetupStrings,
                parityLabels: labels?.nextSettingsStrings,
                ...permissions,
                workspaceRevision: captured.workspaceMoveRevision,
                setupRevision: captured.setupRevision,
                bundleGeneration: captured.bundleGeneration,
                appVersion: nonEmptyVersion(context.appVersion),
                ...(context.appVersionDev ? { appVersionDev: true } : {}),
                bundleVersion: nonEmptyVersion(captured.manifest.version),
                cliVersion,
                hostName: hostname(),
                remote: !isLocalDesktopRequest(request),
                ui,
                colorTheme: state.colorTheme,
                useNamesInLinks: state.useNamesInLinks,
                healthTasksAcknowledged: state.healthTasksAcknowledged,
                healthTasksConsentVersion: state.healthTasksConsentVersion,
                dismissedJobIDs: state.dismissedJobIDs,
                network,
            };
        })),
        "/api/next/settings/save": withSettingsReady(jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const values = requestObject(body.values, "values");
            const { path, target, captured, check } = await checkedTarget(body);
            const nextControl = controlFor(path, captured.manifest, captured.bundleRoot, captured.jobServer);
            const expected = body.expected === undefined ? undefined : requestObject(body.expected, "expected");
            if (Object.entries(values).some(([key, value]) => !editable.some((allowed) => allowed === key)
                || !nextControl.settings?.some((setting) => (setting.key ?? setting.id) === key)
                || !validValue(key, value))) {
                throw new HttpError(400, "Invalid settings");
            }
            let removalsChanged = false;
            if (Object.keys(values).length) {
                const resolved = Object.fromEntries(Object.entries(values)
                    .map(([key, value]) => [key, typeof value === "string" ? resolveNextLocalPath(value) : value]));
                await saveConfigAtPath(nextControl, path, resolved, captured.bundleRoot, async (lockedTarget) => {
                    await check(lockedTarget);
                    if (expected || Object.hasOwn(values, "allow_removals")) {
                        const current = desktopValues(
                            (await loadConfigAtPath(nextControl, lockedTarget, settingTables)).values,
                            workspaceRoots(captured.bundleRoot),
                        );
                        if (expected && Object.entries(expected).some(([key, value]) => !Object.hasOwn(values, key) || current[key] !== value)) {
                            throw new HttpError(409, "workspaceMoveStale");
                        }
                        if (Object.hasOwn(values, "allow_removals")) {
                            removalsChanged = current.allow_removals !== values.allow_removals;
                        }
                    }
                }, settingTables);
            }
            const server = captured.jobServer;
            const config = await loadConfigAtPath(nextControl, target, settingTables);
            if (removalsChanged && server && usesWorkspaceConfig(path, captured.bundleRoot)) {
                const desired = config.values.allow_removals === true;
                const active = server.activeAddress();
                if (active) {
                    if ((active.destructiveAllowed === true) === desired) {
                        removalsNeedingRestart.delete(server);
                    } else {
                        removalsNeedingRestart.add(server);
                    }
                } else if (rootsRestartFailed.has(server)) {
                    // A prior stop/restart failed; preserve the restart warning until recovery succeeds.
                    removalsNeedingRestart.add(server);
                } else {
                    // No job server is running: stop any stale in-flight startup so the next launch
                    // reads the updated config.toml directly without a false restart warning.
                    await withJobServerRestart(server, async () => {
                        const nowActive = server.activeAddress();
                        if (nowActive) {
                            if ((nowActive.destructiveAllowed === true) === desired) {
                                removalsNeedingRestart.delete(server);
                            } else {
                                removalsNeedingRestart.add(server);
                            }
                            return;
                        }
                        if (typeof server.stop === "function") {
                            try {
                                await server.stop();
                            } catch {
                                removalsNeedingRestart.add(server);
                                return;
                            }
                        }
                        removalsNeedingRestart.delete(server);
                    });
                }
            }
            return {
                values: desktopValues(config.values, workspaceRoots(captured.bundleRoot)),
                ...(server && usesWorkspaceConfig(path, captured.bundleRoot)
                    ? { removalsRestartRequired: removalsRestartRequired(config.values.allow_removals, server) }
                    : {}),
            };
        })),
        "/api/next/settings/allowed-roots": withSettingsReady(jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const { path, target, captured, check } = await checkedTarget(body);
            const server = captured.jobServer;
            if (!server || !usesWorkspaceConfig(path, captured.bundleRoot)) throw new HttpError(409, "allowedRootsUnavailable");
            if (body.action === "apply") {
                const roots = await readAllowedRoots(target);
                captured.assertCurrent();
                const outcome = rootsNeedingRestart.has(server) ? await applyAllowedRoots(server, captured, target) : "applied";
                return folderPermissions(roots, await readAllowRemovals(target), server, captured.bundleRoot, outcome === "failed");
            }
            const { roots, changed } = await changeAllowedRoots(path, body.expected, body.action, body.folder, body.confirmedCanonicalPath, check);
            const outcome = changed || rootsNeedingRestart.has(server) ? await applyAllowedRoots(server, captured, target) : "applied";
            return folderPermissions(roots, await readAllowRemovals(target), server, captured.bundleRoot, outcome === "failed");
        })),
        "/api/next/tools": async (request, response) => {
            settingsControl();
            const body = await readBody(request, context);
            const diagnostics = body.diagnostics === true;
            const accept = String(request.headers.accept ?? "").toLowerCase();
            if (!accept.includes("application/x-ndjson")) {
                const payload = await nextToolInventory(context, diagnostics);
                response.writeHead(200, { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" });
                response.end(JSON.stringify(payload));
                return;
            }
            await streamNDJSON(
                response,
                async (emit, signal) => {
                    const inventory = await nextToolInventory(
                        context,
                        diagnostics,
                        (progress) => { void emit({ type: "progress", ...progress }); },
                        signal,
                    );
                    await emit({ type: "complete", inventory });
                },
                () => ({ type: "complete", inventory: { status: "check_failed" } }),
            );
        },
    };
}

function nonEmptyVersion(value: unknown): string | undefined {
    return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

async function localCliVersion(
    context: Pick<RequestHandlerContext, "jobServer" | "manifest" | "bundleRoot">,
): Promise<string | undefined> {
    const active = context.jobServer?.activeAddress();
    if (active) {
        const live = await jobServerVersion(active, AbortSignal.timeout(1_500)).catch(() => undefined);
        if (live) return live;
    }
    return installedCliVersion(context.manifest, context.bundleRoot);
}

function validValue(key: string, value: unknown) {
    if (key === "keep_awake" || key === "atomic_outputs" || key === "allow_removals") return typeof value === "boolean";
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
