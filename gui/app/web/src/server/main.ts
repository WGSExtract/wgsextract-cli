#!/usr/bin/env node
import { writeFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { RequestHandlerContext } from "./routes/context.js";
import { createOneShotBundlePreload, loadLocalizedBundle, loadManifestFromRoot, resolveBundleSourceRoot } from "./bundle-loader.js";
import { createDevReload } from "./dev-reload.js";
import { formatServerUrl } from "./http.js";
import { createJobServer } from "./job-server.js";
import { readAllowRemovals } from "./allow-removals.js";
import { createShutdownController } from "./lifecycle.js";
import { parseArgs } from "./paths.js";
import { appVersion } from "./app-version.js";
import { takeNativePickerEndpoint } from "./path-picker.js";
import { createProcessManager } from "./process-runner.js";
import { takeApiToken } from "./request-guard.js";
import { createRemoteListener } from "./remote-listener.js";
import { createRequestHandler } from "./routes.js";
import { loadRemoteAccessState } from "./routes/remote-access.js";
import { forgetSetupWithStaleTools } from "./setup-runner.js";
import { loadBundleState, replaceBundleContext } from "./bundle-state.js";
import { migrateNetworkSettingsAfterCompletedSetup, readEffectiveNetworkMode } from "./network-settings.js";
import { withCliNetworkPolicy } from "./cli-network-policy.js";
import { createNetworkCostDetector, systemNetworkCost } from "./network-cost/detector.js";
import { queryNetworkCost } from "./network-cost/query.js";
import { prepareBundleWorkspace } from "./workspace.js";
import { moveWorkspace } from "./workspace-move.js";
import { withWorkspaceUse } from "./workspace-activity.js";
import { LinkedMoveFolderError } from "./workspace-move-guard.js";
import { migrateLegacyAppData } from "./workspace-location.js";
import { parseAppUI } from "./ui-preference.js";
import { usersWorkspaceFor, workspaceMoveRevision } from "./users-workspace.js";
import { errorMessage } from "./errors.js";
import { leaveAppImageEnvironment } from "./appimage-environment.js";

const serverDir = path.dirname(fileURLToPath(import.meta.url));
const distRoot = path.resolve(serverDir, "../../..");
const packageRoot = path.resolve(distRoot, "..");
const webRoot = path.join(packageRoot, "web");
const repoRoot = path.resolve(packageRoot, "..");
const args = parseArgs(process.argv.slice(2));
const uiOverride = args.ui === undefined ? undefined : parseAppUI(args.ui);
if (args.networkCostExecutable) {
    systemNetworkCost.detect = createNetworkCostDetector(process.platform, queryNetworkCost, args.networkCostExecutable);
}
// Before anything starts a program: the programs setup and actions run are the system's, not the AppImage's.
leaveAppImageEnvironment();
const sourceBundleRoot = path.resolve(args.bundle ?? path.join(repoRoot, "examples", "WGSExtract"));
const port = Number(args.port ?? process.env.PORT ?? 8787);
const host = args.host ?? "127.0.0.1";
const defaultLocale = args.locale;
const version = appVersion(process.env, repoRoot);
const enableDevReload = process.env.WEBUI_DEV_RELOAD === "1";
const launcherProvidedToken = Boolean(process.env.GFC_API_TOKEN);
const apiToken = takeApiToken();
const nativePicker = takeNativePickerEndpoint(apiToken);
const portFile = process.env.GFC_PORT_FILE;
delete process.env.GFC_PORT_FILE;

const processManager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
const { terminateAllProcesses } = processManager;
const runProcess = withCliNetworkPolicy(processManager.runProcess);
const initialRuntime = await withWorkspaceUse(async () => {
    await migrateLegacyAppData();
    return loadBundleRuntime(sourceBundleRoot, false);
});
let bundleRuntime = { ...initialRuntime, localizedBundleLoader: localizedLoader(initialRuntime, Boolean(args.bundle)) };
let server: Server | undefined;
let boundDesktopPort = port;
let bundleChangeInFlight = false;
/** Loading a bundle and moving its workspace both replace the running bundle, so only one may run at a time. */
async function exclusively<Result>(change: () => Promise<Result>): Promise<Result> {
    if (bundleChangeInFlight) {
        throw new Error("Bundle load already in progress.");
    }
    bundleChangeInFlight = true;
    try {
        return await change();
    }
    finally {
        bundleChangeInFlight = false;
    }
}
const isWildcardHost = host === "0.0.0.0" || host === "::";
let requestHandler: ReturnType<typeof createRequestHandler> | undefined;
const remoteListener = createRemoteListener({
    getDesktopPort: () => boundDesktopPort,
    handleRequest: (request, response) => {
        if (requestHandler) return requestHandler(request, response);
    },
});
const shutdownController = createShutdownController({
    getServer: () => server,
    terminateAllProcesses,
    onShutdown: () => remoteListener.stop(),
});
const devReload = createDevReload({ enabled: enableDevReload, distRoot, webRoot });
const requestContext: RequestHandlerContext = {
    ...(uiOverride === undefined ? {} : { uiOverride }),
    addDevReloadClient: devReload.addClient,
    apiToken,
    apiTokenInjectedByLauncher: launcherProvidedToken,
    appVersion: version.version,
    appVersionDev: version.dev,
    bundleGeneration: 0,
    ...bundleRuntime,
    ...(defaultLocale != null ? { defaultLocale } : {}),
    distRoot,
    enableDevReload,
    ...(enableDevReload ? { devReloadId: devReload.instanceId } : {}),
    // Keep the desktop listener's Host allow-list loopback-only unless bound to a single explicit host.
    // Remote machine hostnames/IPs (including Tailscale) are scoped to the dedicated remote listener.
    hostnames: ["0.0.0.0", "::", "127.0.0.1", "localhost", "::1"].includes(host) ? [] : [host],
    maxBodyBytes: 1_048_576,
    nativePicker,
    remoteListener,
    wildcardHost: isWildcardHost,
    repoRoot,
    runProcess,
    shutdown: shutdownController.shutdown,
    webRoot,
    loadBundle: (requestedSource) => exclusively(async () => {
        const nextRuntime = await replaceBundleContext(
            requestContext,
            () => loadBundleRuntime(requestedSource, false),
            useBundleRuntime,
            terminateAllProcesses,
        );
        void syncRemoteListenerFromConfig();
        return {
            bundleRootPath: nextRuntime.bundleRoot,
            sourceRootPath: nextRuntime.sourceBundleRoot,
            bundleGeneration: requestContext.bundleGeneration,
        };
    }),
    moveWorkspace: (target, emit, signal) => exclusively(async () => {
        let started = false;
        try {
            return await moveWorkspace({
                manifest: bundleRuntime.manifest,
                sourceRoot: bundleRuntime.sourceBundleRoot,
                bundleRoot: bundleRuntime.bundleRoot,
                ...target,
                beforeMove: async () => {
                    await terminateAllProcesses();
                    started = true;
                },
                onProgress: (percent) => emit({ type: "progress", percent }),
                signal,
            });
        }
        catch (error) {
            if (error instanceof LinkedMoveFolderError) started = false;
            throw error;
        }
        finally {
            // From wherever the users workspace is recorded now, even when a step after the move itself failed.
            if (started) {
                useBundleRuntime(await loadBundleRuntime(bundleRuntime.sourceBundleRoot, false));
                void syncRemoteListenerFromConfig();
            }
        }
    }),
};

async function syncRemoteListenerFromConfig() {
    try {
        const config = await loadRemoteAccessState(requestContext);
        const status = await remoteListener.sync({
            enabled: config.enabled && Boolean(config.passwordHash),
            configuredPort: config.remotePort,
            extraAllowedHosts: config.allowedHosts,
        });
        if (status.listening && status.port !== undefined) {
            console.log(`Remote access Web UI listening on port ${status.port}`);
        }
    } catch (error) {
        console.warn(`Could not synchronize remote access listener: ${errorMessage(error)}`);
    }
}

function useBundleRuntime(nextRuntime: Awaited<ReturnType<typeof loadBundleRuntime>>) {
    bundleRuntime = nextRuntime;
    // Workspace moves already have their own revision; a failed move can rebuild the same runtime.
    Object.assign(requestContext, nextRuntime);
}

shutdownController.installParentMonitor();
shutdownController.installShutdownHandlers();

requestHandler = createRequestHandler(requestContext);
const listeningServer = createServer(requestHandler);
server = listeningServer;
listeningServer.listen(port, host, () => {
    const address = listeningServer.address();
    const boundPort = typeof address === "object" && address ? address.port : port;
    boundDesktopPort = boundPort;
    console.log(`WGS Extract GUI Web UI: ${formatServerUrl(host, boundPort)}`);
    console.log(`Bundle source: ${bundleRuntime.sourceBundleRoot}`);
    console.log(`Bundle workspace: ${bundleRuntime.bundleRoot}`);
    console.log(`Users workspace: ${usersWorkspaceFor(bundleRuntime.bundleRoot)}`);
    void syncRemoteListenerFromConfig();
    if (portFile) {
        writeFile(portFile, `${boundPort}\n`).catch((error) => {
            console.error(`Could not write GFC_PORT_FILE: ${errorMessage(error)}`);
            shutdownController.shutdown("portFileError");
        });
    }
});

devReload.installWatcher();

async function loadBundleRuntime(requestedSource: string, preload: boolean) {
    const resolvedSourceBundleRoot = await resolveBundleSourceRoot(requestedSource);
    const sourceManifest = await loadManifestFromRoot(resolvedSourceBundleRoot);
    const resolvedBundleRoot = await prepareBundleWorkspace(sourceManifest, resolvedSourceBundleRoot);
    const manifest = await loadManifestFromRoot(resolvedBundleRoot);
    if (manifest.id === "wgs-extract") {
        const status = (await loadBundleState(resolvedBundleRoot)).setupRun?.status;
        if (status === "ok" || status === "warning") await migrateNetworkSettingsAfterCompletedSetup();
    }
    await forgetSetupWithStaleTools(manifest, resolvedBundleRoot);
    const runtime = {
        sourceBundleRoot: resolvedSourceBundleRoot,
        bundleRoot: resolvedBundleRoot,
        manifest,
        workspaceMoveRevision: await workspaceMoveRevision(manifest),
        jobServer: manifest.jobServer
            ? createJobServer(
                manifest.jobServer,
                resolvedBundleRoot,
                processManager.runProcess,
                readEffectiveNetworkMode,
                { readAllowRemovals: () => readAllowRemovals(path.join(usersWorkspaceFor(resolvedBundleRoot), "config.toml")) },
            )
            : undefined,
        dynamicActions: new Map(),
    };
    return { ...runtime, localizedBundleLoader: localizedLoader(runtime, preload) };
}

function localizedLoader(runtime: { bundleRoot: string; sourceBundleRoot: string }, preload: boolean) {
    return createOneShotBundlePreload(
        (locale, preferredLocales = []) => loadLocalizedBundle(locale, repoRoot, runtime.bundleRoot, runtime.sourceBundleRoot, preferredLocales),
        defaultLocale,
        preload,
    );
}
