import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { DataSourceProcessError } from "./action-runner.js";
import { errorMessage, HttpError } from "./errors.js";
import { json, notFound } from "./http.js";
import { requireNetworkChoice } from "./network-settings.js";
import { passwordFingerprint } from "./remote-access-config.js";
import { hasSessionCookie, RemoteAccessStore } from "./remote-access.js";
import {
    apiTokenHeader,
    applySecurityHeaders,
    guardRequest,
    hasForwardedHeaders,
    isJobServerBridgePath,
    isLocalDesktopRequest,
    isRemoteListenerRequest,
    isTrustedDesktopRequest,
    requireLocalDesktopRequest,
} from "./request-guard.js";
import { ResultPaths } from "./result-paths.js";
import { tokenMatches } from "./token-comparison.js";
import { actionRoutes } from "./routes/actions.js";
import { assetRoutes } from "./routes/assets.js";
import { bundleRoutes, serveBundleInfo } from "./routes/bundle.js";
import type { PostRoutes, RequestHandlerContext } from "./routes/context.js";
import { docsRoutes } from "./routes/docs.js";
import { geneRoutes } from "./routes/gene.js";
import { assertCurrentBundleGeneration } from "./routes/json.js";
import { serveJobServerBridge } from "./routes/job-server.js";
import { nextReferenceRoutes } from "./routes/next-references.js";
import { nextFullLog, serveNextJobs } from "./routes/next-jobs.js";
import { hasFileNavigationGrant, isNextFilesPath, serveNextFiles } from "./routes/next-files.js";
import { nextProblemReportRoutes } from "./routes/next-problem-report.js";
import { nextSettingsRoutes } from "./routes/next-settings.js";
import { nextSetupRoutes } from "./routes/next-setup.js";
import { nextStorageRoutes } from "./routes/next-storage.js";
import {
    isRemoteAccessSuppressed,
    loadRemoteAccessState,
    remoteAccessPostRoutes,
    serveRemoteAccessStatus,
    type RemoteAccessAuthInfo,
} from "./routes/remote-access.js";
import { settingsRoutes } from "./routes/settings.js";
import { setupRoutes } from "./routes/setup.js";
import { viewerRoutes } from "./routes/viewer.js";
import { withCurrentWorkspace, workspaceRoutes } from "./routes/workspace.js";

const networkChoiceRoutes = new Set([
    "/api/bundle/load",
    "/api/gene/prerequisites/install/stream", "/api/prerequisites/install/stream",
    "/api/run/stream", "/api/datasource", "/api/precheck",
]);
const externalNetworkRoutes = new Set(["/api/viewer/remote/open", "/api/gene/iobio/open", "/api/certification/open", "/api/docs/open",
    "/api/next/docs/link", "/api/next/problem-report/open"]);
const nativeRoutes = new Set([
    "/api/open-bundle-workspace", "/api/path/pick", "/api/result/open",
    "/api/config/save", "/api/next/settings/allowed-roots", "/api/workspace-location/move",
    "/api/remote-access/config", "/api/remote-access/sessions/revoke",
]);

const independentlyGuardedRoutes = new Set([
    "/api/workspace-location/move", "/api/setup/stream", "/api/uninstall/stream",
    "/api/next/settings", "/api/next/settings/save", "/api/next/settings/allowed-roots",
    "/api/path/pick", "/api/shutdown", "/api/run/stop", "/api/run/detach", "/api/gene/iobio/open", "/api/certification/open", "/api/docs/open",
    "/api/ui-preference",
    "/api/remote-access/login", "/api/remote-access/logout", "/api/remote-access/config", "/api/remote-access/sessions/revoke",
]);

export function createRequestHandler(context: RequestHandlerContext) {
    const resultPaths = new ResultPaths();
    const viewer = viewerRoutes(context);
    const serveAsset = assetRoutes(context);
    const remoteAccessStore = context.remoteAccessStore ?? new RemoteAccessStore({
        storePath: () => path.join(context.bundleRoot, "remote-sessions.json"),
    });
    const requestAuth = new WeakMap<IncomingMessage, RemoteAccessAuthInfo>();
    const desktopOutputRequests = new WeakSet<IncomingMessage>();
    const postRoutes: PostRoutes = {
        ...viewer.post,
        ...geneRoutes(context, resultPaths),
        ...docsRoutes(context),
        ...actionRoutes(context, resultPaths, (request) => desktopOutputRequests.has(request)),
        ...setupRoutes(context),
        ...bundleRoutes(context),
        ...workspaceRoutes(context),
        ...settingsRoutes(context),
        ...nextReferenceRoutes(context),
        ...nextSettingsRoutes(context, (request) => requestAuth.get(request)?.remoteSession),
        ...nextSetupRoutes(context),
        ...nextStorageRoutes(context),
        ...nextProblemReportRoutes(context),
        ...remoteAccessPostRoutes(context, remoteAccessStore, (request) => requestAuth.get(request)),
    };
    return async (request: IncomingMessage, response: ServerResponse) => {
        applySecurityHeaders(response);
        let jobServerRequest = false;
        try {
            const url = new URL(request.url ?? "/", "http://localhost");
            const method = request.method ?? "GET";
            jobServerRequest = isJobServerBridgePath(url.pathname);
            const suppliedToken = request.headers[apiTokenHeader];
            const remoteListenerReq = isRemoteListenerRequest(request);
            const desktopAuthenticated = !remoteListenerReq && !hasForwardedHeaders(request)
                && suppliedToken !== undefined && tokenMatches(suppliedToken, context.apiToken);
            const jobResultRequest = url.pathname === "/api/next/jobs" || url.pathname.startsWith("/api/next/jobs/") || nextFullLog.test(url.pathname);
            const jobFileRequest = isNextFilesPath(url.pathname);
            const outputSessionRoute = jobServerRequest || jobResultRequest || jobFileRequest || url.pathname === "/api/run/stream";
            const needsRemoteConfig = outputSessionRoute || !isTrustedDesktopRequest(request) || url.pathname.startsWith("/api/remote-access/");
            const remoteConfig = needsRemoteConfig ? await loadRemoteAccessState(context) : { enabled: false };
            const suppressedBeforeAuth = isRemoteAccessSuppressed(context);
            if (needsRemoteConfig && (!remoteConfig.enabled || !remoteConfig.passwordHash || suppressedBeforeAuth)) {
                remoteAccessStore.destroyActiveResponses();
            }
            const authenticatedSession = !desktopAuthenticated && !suppressedBeforeAuth && remoteConfig.enabled && remoteConfig.passwordHash && hasSessionCookie(request)
                ? await remoteAccessStore.authenticate(request.headers.cookie, passwordFingerprint(remoteConfig.passwordHash))
                : undefined;
            // Re-read suppression after await authenticate(), which can pause on a last-seen write.
            const remoteAccessSuppressed = isRemoteAccessSuppressed(context);
            if (needsRemoteConfig && remoteAccessSuppressed) {
                remoteAccessStore.destroyActiveResponses();
            }
            const remoteSession = remoteAccessSuppressed ? undefined : authenticatedSession;
            const authInfo: RemoteAccessAuthInfo = { desktopAuthenticated, remoteSession, config: remoteConfig };
            requestAuth.set(request, authInfo);
            const allowPublicAuth = (method === "GET" && url.pathname === "/api/remote-access/status")
                || (method === "POST" && (url.pathname === "/api/remote-access/login" || url.pathname === "/api/remote-access/logout"));
            // Host allow-list scoping: machine LAN/Tailscale hostnames apply to the remote listener
            // (or non-desktop traffic on an explicit wildcard launch when remote access is enabled),
            // never to the loopback desktop listener.
            const hostnames = remoteListenerReq
                ? [...(context.remoteListener?.allowedHostnames() ?? []), ...(context.hostnames ?? [])]
                : (context.wildcardHost && remoteConfig.enabled && !isLocalDesktopRequest(request)
                    ? [...(context.hostnames ?? []), ...(context.remoteListener?.allowedHostnames() ?? [])]
                    : (context.hostnames ?? []));
            guardRequest(request, url.pathname, {
                apiToken: context.apiToken,
                hostnames,
                allowPublicAuth,
                remoteSession,
                remoteAccessSuppressed,
                allowNavigation: () => hasFileNavigationGrant(request, url.pathname, context),
            });
            const desktopFileNavigation = jobFileRequest && !remoteSession && hasFileNavigationGrant(request, url.pathname, context);
            const desktopOutput = outputSessionRoute && (desktopAuthenticated || desktopFileNavigation)
                && isLocalDesktopRequest(request) && !remoteConfig.enabled && !context.wildcardHost;
            if (desktopOutput) desktopOutputRequests.add(request);
            const trackRemoteResponse = Boolean(remoteSession) && url.pathname !== "/api/remote-access/logout";
            const untrackRemoteResponse = trackRemoteResponse && remoteSession
                ? remoteAccessStore.trackResponse(remoteSession.id, response)
                : undefined;
            if (trackRemoteResponse && !untrackRemoteResponse) {
                throw new HttpError(401, "Missing or invalid API token.", "unauthorized");
            }
            try {
                if (method === "GET" && url.pathname === "/api/remote-access/status") {
                    await serveRemoteAccessStatus(request, response, context, remoteAccessStore, authInfo);
                    return;
                }
                if (jobFileRequest) {
                    await serveNextFiles(request, response, url, context, remoteSession, desktopOutput);
                    return;
                }
                if (jobServerRequest) {
                    await serveJobServerBridge(request, response, url, context, desktopOutput);
                    return;
                }
                const headOnly = method === "HEAD";
                if (jobResultRequest) {
                    await serveNextJobs(request, response, url, context, desktopOutput);
                    return;
                }
                if (url.pathname.startsWith("/viewer-remote-data/")) {
                    await viewer.serveRemoteData(request, response, url.pathname);
                    return;
                }
                if (url.pathname.startsWith("/viewer-data/")) {
                    await viewer.serveLocalData(request, response, url.pathname);
                    return;
                }
                if (method === "GET" || method === "HEAD") {
                    if (await serveAsset(url, request, response, headOnly, remoteConfig.enabled)) return;
                    if (await serveBundleInfo(url, request, response, context, remoteSession ? () => isRemoteAccessSuppressed(context) : undefined)) return;
                    if (url.pathname.startsWith("/api/")) throw new HttpError(404, "Not found");
                    notFound(response);
                    return;
                }
                const postRoute = postRoutes[url.pathname];
                if (method === "POST" && postRoute) {
                    if (nativeRoutes.has(url.pathname)) requireLocalDesktopRequest(request);
                    if (networkChoiceRoutes.has(url.pathname)) await requireNetworkChoice();
                    if (externalNetworkRoutes.has(url.pathname)) await requireNetworkChoice("external");
                    assertCurrentBundleGeneration(context, request, url.pathname);
                    if (independentlyGuardedRoutes.has(url.pathname)) {
                        await postRoute(request, response);
                    } else {
                        await withCurrentWorkspace(context, () => postRoute(request, response), request);
                    }
                    return;
                }
                throw new HttpError(url.pathname in postRoutes ? 405 : 404, "Not found");
            } finally {
                untrackRemoteResponse?.();
            }
        }
        catch (error) {
            if (response.destroyed) {
                return;
            }
            if (response.headersSent) {
                if (!response.writableEnded) {
                    response.end();
                }
                return;
            }
            const status = error instanceof HttpError ? error.status : 500;
            if (jobServerRequest) {
                const code = error instanceof HttpError ? error.code : undefined;
                json(response, { error: { code: code ?? "bridge_request_failed",
                    message: error instanceof HttpError ? error.message : "The desktop job-server request failed." } }, status);
                return;
            }
            json(response, {
                error: errorMessage(error),
                ...(error instanceof HttpError && error.code ? { code: error.code } : {}),
                ...(error instanceof DataSourceProcessError ? { dataSourceError: error.diagnostic } : {}),
            }, status);
        }
    };
}
