import type { IncomingMessage, ServerResponse } from "node:http";
import { hostname } from "node:os";
import path from "node:path";
import { loadBundleState } from "../bundle-state.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { findConfigEditorControl } from "../manifest-lookup.js";
import { configPath } from "../paths.js";
import {
    hashRemotePassword,
    passwordFingerprint,
    readRemoteAccessConfig,
    validateRemotePassword,
    verifyRemotePassword,
    writeRemoteAccessConfig,
    type RemoteAccessConfig,
} from "../remote-access-config.js";
import {
    buildSessionCookie,
    isValidSessionId,
    type RemoteAccessStore,
    type RemoteSessionSummary,
} from "../remote-access.js";
import type { RemoteListenerStatus } from "../remote-listener.js";
import { isHttpsRequest, isLocalDesktopRequest, requireLocalDesktopRequest } from "../request-guard.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";

export async function remoteAccessConfigFilePath(context: RequestHandlerContext): Promise<string> {
    if (context.manifest?.id === "wgs-extract") {
        try {
            const control = findConfigEditorControl(context.manifest, "wgs_settings");
            const state = await loadBundleState(context.bundleRoot);
            return configPath(control, state.configFilePaths[control.id], context.bundleRoot);
        } catch {
            // Fall back to users workspace config.toml when test manifests omit wgs_settings.
        }
    }
    return path.join(usersWorkspaceFor(context.bundleRoot), "config.toml");
}

export async function loadRemoteAccessState(context: RequestHandlerContext): Promise<RemoteAccessConfig> {
    return readRemoteAccessConfig(await remoteAccessConfigFilePath(context));
}

function clientRateLimitKey(request: IncomingMessage): string {
    return (request.socket.remoteAddress ?? "unknown").replace(/^::ffff:/i, "");
}

export interface RemoteAccessAuthInfo {
    desktopAuthenticated: boolean;
    remoteSession?: RemoteSessionSummary | undefined;
    config: RemoteAccessConfig;
}

function listenerFields(status: RemoteListenerStatus) {
    return {
        remoteListening: status.listening,
        ...(status.port !== undefined ? { remotePort: status.port } : {}),
        remoteUrls: status.urls,
        ...(status.error ? { remoteError: status.error } : {}),
    };
}

async function readListenerStatus(context: RequestHandlerContext, config: RemoteAccessConfig): Promise<RemoteListenerStatus> {
    if (!context.remoteListener) {
        return { listening: false, urls: [] };
    }
    return context.remoteListener.status(config.allowedHosts);
}

async function syncListener(
    context: RequestHandlerContext,
    enabled: boolean,
    config: Pick<RemoteAccessConfig, "remotePort" | "allowedHosts">,
): Promise<RemoteListenerStatus> {
    if (!context.remoteListener) {
        return { listening: false, urls: [] };
    }
    return context.remoteListener.sync({
        enabled,
        configuredPort: config.remotePort,
        extraAllowedHosts: config.allowedHosts,
    });
}

export async function serveRemoteAccessStatus(
    request: IncomingMessage,
    response: ServerResponse,
    context: RequestHandlerContext,
    store: RemoteAccessStore,
    auth: RemoteAccessAuthInfo,
) {
    if (auth.desktopAuthenticated && isLocalDesktopRequest(request)) {
        const sessions = auth.config.enabled && auth.config.passwordHash
            ? await store.listSessions(passwordFingerprint(auth.config.passwordHash))
            : [];
        const listener = await readListenerStatus(context, auth.config);
        json(response, {
            enabled: auth.config.enabled,
            hasPassword: Boolean(auth.config.passwordHash),
            remote: false,
            hostName: hostname(),
            sessions,
            ...listenerFields(listener),
        });
        return;
    }
    if (!auth.config.enabled) {
        throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
    }
    json(response, {
        enabled: true,
        authenticated: Boolean(auth.remoteSession),
        remote: true,
        hostName: hostname(),
        ...(auth.remoteSession ? { session: auth.remoteSession } : {}),
    });
}

export function remoteAccessPostRoutes(
    context: RequestHandlerContext,
    store: RemoteAccessStore,
    getAuth: (request: IncomingMessage) => RemoteAccessAuthInfo | undefined,
): PostRoutes {
    return {
        "/api/remote-access/login": async (request, response) => {
            // Reserve rate-limit capacity synchronously before any await so concurrent requests
            // cannot bypass per-IP or global limits while reading the body or running scrypt.
            const auth = getAuth(request);
            if (auth && (!auth.config.enabled || !auth.config.passwordHash)) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            const clientKey = clientRateLimitKey(request);
            const reservation = store.reserveLoginAttempt(clientKey);
            if (!reservation.allowed) {
                response.setHeader("retry-after", String(reservation.retryAfterSeconds));
                json(response, {
                    error: "Too many failed sign-in attempts. Try again later.",
                    code: "rate_limited",
                    retryAfterSeconds: reservation.retryAfterSeconds,
                }, 429);
                return;
            }
            try {
                const config = auth?.config ?? await loadRemoteAccessState(context);
                if (!config.enabled || !config.passwordHash) {
                    reservation.finalize("aborted");
                    throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
                }
                const body = await readBody(request, context);
                const password = typeof body.password === "string" ? body.password : "";
                const valid = await verifyRemotePassword(password, config.passwordHash);
                if (!valid) {
                    reservation.finalize("failed");
                    throw new HttpError(401, "Incorrect password.", "invalid_password");
                }
                reservation.finalize("succeeded");
                const { session, cookieValue } = await store.createSession(
                    passwordFingerprint(config.passwordHash),
                    request.headers["user-agent"],
                );
                response.setHeader("set-cookie", buildSessionCookie(cookieValue, { https: isHttpsRequest(request) }));
                json(response, { authenticated: true, session });
            } finally {
                reservation.finalize("aborted");
            }
        },
        "/api/remote-access/logout": async (request, response) => {
            const auth = getAuth(request);
            if (auth?.remoteSession) {
                await store.revokeSession(auth.remoteSession.id);
            }
            response.setHeader("set-cookie", buildSessionCookie("", { https: isHttpsRequest(request), clear: true }));
            json(response, { ok: true });
        },
        "/api/remote-access/config": jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const action = body.action;
            const filePath = await remoteAccessConfigFilePath(context);
            if (action === "enable") {
                const password = validateRemotePassword(body.password);
                const passwordHash = await hashRemotePassword(password);
                const previous = await readRemoteAccessConfig(filePath);
                await writeRemoteAccessConfig(filePath, { enabled: true, passwordHash });
                try {
                    const listener = await syncListener(context, true, previous);
                    await store.revokeAll();
                    return { enabled: true, hasPassword: true, sessions: [], ...listenerFields(listener) };
                } catch (error) {
                    // Roll back config.toml so we never report remote access enabled if the listener could not bind.
                    await writeRemoteAccessConfig(
                        filePath,
                        previous.enabled && previous.passwordHash
                            ? { enabled: true, passwordHash: previous.passwordHash }
                            : { enabled: false },
                    ).catch(() => undefined);
                    throw error;
                }
            }
            if (action === "change_password") {
                const current = await readRemoteAccessConfig(filePath);
                if (!current.enabled) {
                    throw new HttpError(409, "Remote access is currently turned off.", "remote_access_disabled");
                }
                const password = validateRemotePassword(body.password);
                const passwordHash = await hashRemotePassword(password);
                await writeRemoteAccessConfig(filePath, { enabled: true, passwordHash });
                await store.revokeAll();
                const listener = await syncListener(context, true, current);
                return { enabled: true, hasPassword: true, sessions: [], ...listenerFields(listener) };
            }
            if (action === "disable") {
                const current = await readRemoteAccessConfig(filePath);
                await writeRemoteAccessConfig(filePath, { enabled: false });
                await store.revokeAll();
                const listener = await syncListener(context, false, current);
                return { enabled: false, hasPassword: false, sessions: [], ...listenerFields(listener) };
            }
            throw new HttpError(400, "Invalid remote access action.", "invalid_remote_access_action");
        }),
        "/api/remote-access/sessions/revoke": jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            if (body.all === true) {
                await store.revokeAll();
            } else {
                if (!isValidSessionId(body.id)) {
                    throw new HttpError(400, "Invalid session ID.", "invalid_session_id");
                }
                await store.revokeSession(body.id);
            }
            const config = await loadRemoteAccessState(context);
            const sessions = config.enabled && config.passwordHash
                ? await store.listSessions(passwordFingerprint(config.passwordHash))
                : [];
            return { sessions };
        }),
    };
}
