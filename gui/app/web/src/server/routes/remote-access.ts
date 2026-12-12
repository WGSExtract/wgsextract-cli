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
    hasSessionCookie,
    isValidSessionId,
    type RemoteAccessStore,
    type RemoteSessionSummary,
} from "../remote-access.js";
import type { RemoteListenerStatus } from "../remote-listener.js";
import {
    hasRemoteSessionCookie,
    isHttpsRequest,
    isLocalDesktopRequest,
    remoteAccessSuppressedError,
    requireLocalDesktopRequest,
} from "../request-guard.js";
import { realPathAllowingMissing } from "../settings-lock.js";
import { usersWorkspaceFor } from "../users-workspace.js";
import { captureBundleSnapshot } from "./bundle.js";
import type { PostRoutes, RequestHandlerContext } from "./context.js";
import { jsonRoute, readBody } from "./json.js";
import { assertCurrentWorkspace, withCurrentWorkspace } from "./workspace.js";

async function activeConfigFilePath(
    manifest: RequestHandlerContext["manifest"] | undefined,
    bundleRoot: string,
): Promise<string> {
    if (manifest?.id === "wgs-extract") {
        try {
            const control = findConfigEditorControl(manifest, "wgs_settings");
            const state = await loadBundleState(bundleRoot);
            return configPath(control, state.configFilePaths[control.id], bundleRoot);
        } catch {
            // Fall back to users workspace config.toml when test manifests omit wgs_settings.
        }
    }
    return path.join(usersWorkspaceFor(bundleRoot), "config.toml");
}

export async function remoteAccessConfigFilePath(context: RequestHandlerContext): Promise<string> {
    return activeConfigFilePath(context.manifest, context.bundleRoot);
}

async function captureRemoteConfigTarget(context: RequestHandlerContext, request?: IncomingMessage) {
    const captured = captureBundleSnapshot(context);
    captured.assertCurrent();
    const initialRevision = await assertCurrentWorkspace(context, request);
    const filePath = await activeConfigFilePath(captured.manifest, captured.bundleRoot);
    const target = await realPathAllowingMissing(filePath);
    const stale = () => new HttpError(409, "The active settings file has changed.", "settings_target_changed");
    captured.assertCurrent();
    const check = async (lockedTarget: string) => {
        captured.assertCurrent();
        const currentRevision = await assertCurrentWorkspace(context, request);
        if (currentRevision !== initialRevision) {
            throw new HttpError(409, "workspaceMoveStale");
        }
        if (
            lockedTarget !== target
            || await activeConfigFilePath(captured.manifest, captured.bundleRoot) !== filePath
            || await realPathAllowingMissing(filePath) !== target
        ) {
            throw stale();
        }
        captured.assertCurrent();
    };
    return { filePath, target, captured, check };
}

export async function loadRemoteAccessState(context: RequestHandlerContext): Promise<RemoteAccessConfig> {
    return readRemoteAccessConfig(await remoteAccessConfigFilePath(context));
}

/** True for the errors `check` throws when the active settings file is no longer the one captured. */
function isStaleSettingsTarget(error: unknown): boolean {
    return error instanceof HttpError && (
        error.code === "settings_target_changed"
        || error.message === "workspaceMoveStale"
        || error.message === "setupBundleChanged"
    );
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

/**
 * Contexts whose remote access stays suppressed after enable or change_password failed to roll back, so
 * config.toml may still be on with the password that change reported as failed, or requests paused with the
 * earlier enabled config may still hold a session. The listener stays stopped, and login and remote sessions
 * are refused on every listener, including a primary server bound to a wildcard address. Only a successful
 * enable, change_password or disable in Settings clears it.
 */
const remoteListenSuppressed = new WeakSet<RequestHandlerContext>();

export function isRemoteAccessSuppressed(context: RequestHandlerContext): boolean {
    return remoteListenSuppressed.has(context);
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
            pendingRevocations: store.hasPendingRevocations(),
            signOutAllNotDurable: store.hasSignOutAllNotDurable(),
            sessionsUnreadable: store.activeStoreReadError() !== undefined,
            ...listenerFields(listener),
        });
        return;
    }
    if (!auth.config.enabled) {
        throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
    }
    if (isRemoteAccessSuppressed(context)) {
        throw remoteAccessSuppressedError();
    }
    json(response, {
        enabled: true,
        authenticated: Boolean(auth.remoteSession),
        remote: true,
        hostName: hostname(),
        ...(auth.remoteSession ? { session: auth.remoteSession } : {}),
    });
}

type RemoteAccessTransition = <T>(work: () => Promise<T>) => Promise<T>;
const remoteAccessTransitions = new WeakMap<RequestHandlerContext, RemoteAccessTransition>();

/**
 * One async mutex per server context serializes enable, password-change, disable, session revocation,
 * post-verification session creation, and the startup, bundle-load and workspace-move listener sync,
 * so overlapping transitions never reorder config writes, listener state, or session pruning.
 */
function remoteAccessTransitionFor(context: RequestHandlerContext): RemoteAccessTransition {
    let transition = remoteAccessTransitions.get(context);
    if (!transition) {
        let transitionQueue: Promise<unknown> = Promise.resolve();
        transition = <T>(work: () => Promise<T>): Promise<T> => {
            const next = transitionQueue.then(work, work);
            transitionQueue = next.catch(() => undefined);
            return next;
        };
        remoteAccessTransitions.set(context, transition);
    }
    return transition;
}

/**
 * Starts or stops the remote listener to match config.toml. The config read and the listener change
 * run inside the transition mutex, so a stale read can't undo a concurrent enable or disable.
 */
export function syncRemoteListenerFromConfig(context: RequestHandlerContext): Promise<RemoteListenerStatus> {
    return remoteAccessTransitionFor(context)(async () => {
        const config = await loadRemoteAccessState(context);
        const listen = config.enabled && Boolean(config.passwordHash) && !remoteListenSuppressed.has(context);
        return syncListener(context, listen, config);
    });
}

export function remoteAccessPostRoutes(
    context: RequestHandlerContext,
    store: RemoteAccessStore,
    getAuth: (request: IncomingMessage) => RemoteAccessAuthInfo | undefined,
): PostRoutes {
    const withRemoteAccessTransition = remoteAccessTransitionFor(context);

    const hashPassword = (password: string) => (context.remoteAccessCrypto?.hashPassword ?? hashRemotePassword)(password);
    const verifyPassword = (password: string, storedHash: string) => (
        context.remoteAccessCrypto?.verifyPassword ?? verifyRemotePassword
    )(password, storedHash);

    /**
     * Fail closed when enable or change_password couldn't restore the previous settings: stop the listener
     * and keep it stopped, then turn remote access off in the same settings file so the next launch doesn't
     * listen with the password this attempt reported as failed. A settings file that is no longer the
     * active target (for example a retargeted config.toml symlink) is left alone.
     */
    const turnOffAfterFailedRollback = async (
        filePath: string,
        check: (lockedTarget: string) => Promise<void>,
        previous: RemoteAccessConfig,
    ): Promise<HttpError> => {
        remoteListenSuppressed.add(context);
        store.destroyActiveResponses();
        await syncListener(context, false, previous).catch(() => undefined);
        try {
            await check(await realPathAllowingMissing(filePath));
            await writeRemoteAccessConfig(filePath, { enabled: false }, check);
        } catch (error) {
            if (isStaleSettingsTarget(error)) {
                return new HttpError(
                    500,
                    "Could not update remote access, and the settings file changed before it could be restored. "
                    + "The remote listener is stopped, but the earlier settings file may still have remote access on "
                    + "with the password you just entered. Turn remote access off.",
                    "remote_access_rollback_target_changed",
                );
            }
            return new HttpError(
                500,
                "Could not update remote access or turn it off. config.toml still has remote access on with the password "
                + "you just entered, and the app will listen with it the next time it starts. Turn remote access off.",
                "remote_access_rollback_failed",
            );
        }
        // Keep suppression on: sessions revoked here (or left behind by a failed revocation write) must
        // not resume a request paused with the earlier enabled config. Only Settings clears it.
        await store.revokeAll().catch(() => undefined);
        return new HttpError(500, "Could not update remote access, so it was turned off.", "remote_access_rolled_back_off");
    };

    return {
        "/api/remote-access/login": async (request, response) => {
            // Reserve rate-limit capacity synchronously before any await so concurrent requests
            // cannot bypass per-IP or global limits while reading the body or running scrypt.
            const auth = getAuth(request);
            if (auth && (!auth.config.enabled || !auth.config.passwordHash)) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            if (isRemoteAccessSuppressed(context)) {
                throw remoteAccessSuppressedError();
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
                if (isRemoteAccessSuppressed(context)) {
                    reservation.finalize("aborted");
                    throw remoteAccessSuppressedError();
                }
                const body = await readBody(request, context);
                if (isRemoteAccessSuppressed(context)) {
                    reservation.finalize("aborted");
                    throw remoteAccessSuppressedError();
                }
                const password = typeof body.password === "string" ? body.password : "";
                const valid = await verifyPassword(password, config.passwordHash);
                if (isRemoteAccessSuppressed(context)) {
                    reservation.finalize("aborted");
                    throw remoteAccessSuppressedError();
                }
                if (!valid) {
                    reservation.finalize("failed");
                    throw new HttpError(401, "Incorrect password.", "invalid_password");
                }
                const verifiedFingerprint = passwordFingerprint(config.passwordHash);
                const { session, cookieValue } = await withRemoteAccessTransition(async () => {
                    const currentConfig = await loadRemoteAccessState(context);
                    if (!currentConfig.enabled || !currentConfig.passwordHash) {
                        reservation.finalize("aborted");
                        throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
                    }
                    if (isRemoteAccessSuppressed(context)) {
                        reservation.finalize("aborted");
                        throw remoteAccessSuppressedError();
                    }
                    const currentFingerprint = passwordFingerprint(currentConfig.passwordHash);
                    if (currentFingerprint !== verifiedFingerprint) {
                        reservation.finalize("failed");
                        throw new HttpError(401, "Incorrect password.", "invalid_password");
                    }
                    const created = await store.createSession(currentFingerprint, request.headers["user-agent"]);
                    reservation.finalize("succeeded");
                    return created;
                });
                if (isRemoteAccessSuppressed(context)) {
                    throw remoteAccessSuppressedError();
                }
                response.setHeader("set-cookie", buildSessionCookie(cookieValue, { https: isHttpsRequest(request) }));
                json(response, { authenticated: true, session });
            } finally {
                reservation.finalize("aborted");
            }
        },
        "/api/remote-access/logout": async (request, response) => {
            const auth = getAuth(request);
            let session = auth?.remoteSession;
            // routes.ts skips cookie authentication on direct desktop requests and desktop-token requests
            // so a port-shared wgse_session cookie never authorizes or classifies desktop traffic as remote (#2647).
            // Logout still authenticates the cookie so signing out on the desktop port revokes the session
            // and closes its open streams on the remote listener.
            if (
                !session
                && (auth?.desktopAuthenticated || !hasRemoteSessionCookie(request))
                && hasSessionCookie(request)
                && auth?.config.enabled
                && auth.config.passwordHash
                && !isRemoteAccessSuppressed(context)
            ) {
                session = await store.authenticate(request.headers.cookie, passwordFingerprint(auth.config.passwordHash));
            }
            if (session) {
                await store.revokeSession(session.id);
            } else {
                // Taken before the flush below, whose reload can clear it: authentication then couldn't read the
                // sessions file, so this cookie's session may still be in it (#2377).
                const readErrorAtAuthentication = store.activeStoreReadError();
                // A retry after a failed write no longer finds its session in memory; it succeeds only
                // once that revocation is on disk, so a restart can't restore the session.
                await store.flushPendingRevocations();
                if (hasSessionCookie(request)) {
                    // Once the file can be read again, sign out the session authentication couldn't find in it.
                    const passwordHash = auth?.config.passwordHash;
                    if (readErrorAtAuthentication && passwordHash && !store.activeStoreReadError()) {
                        const retried = await store.authenticate(request.headers.cookie, passwordFingerprint(passwordHash));
                        if (retried) await store.revokeSession(retried.id);
                    }
                    // While the sessions file can't be read, this cookie's session may still be in it and become valid
                    // again once it can be read, so the sign-out fails instead of reporting success (#2377).
                    const readError = store.activeStoreReadError();
                    if (readError) throw readError;
                }
            }
            response.setHeader("set-cookie", buildSessionCookie("", { https: isHttpsRequest(request), clear: true }));
            json(response, { ok: true });
        },
        "/api/remote-access/config": jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const action = body.action;
            if (action !== "enable" && action !== "change_password" && action !== "disable") {
                throw new HttpError(400, "Invalid remote access action.", "invalid_remote_access_action");
            }
            if (action === "disable") {
                return withCurrentWorkspace(context, () => withRemoteAccessTransition(async () => {
                    const { filePath, check } = await captureRemoteConfigTarget(context, request);
                    const current = await readRemoteAccessConfig(filePath);
                    await check(await realPathAllowingMissing(filePath));
                    await writeRemoteAccessConfig(filePath, { enabled: false }, check);
                    remoteListenSuppressed.delete(context);
                    store.destroyActiveResponses();
                    const listener = await syncListener(context, false, current);
                    await store.revokeAll();
                    return { enabled: false, hasPassword: false, sessions: [], ...listenerFields(listener) };
                }), request);
            }
            const password = validateRemotePassword(body.password);
            return withCurrentWorkspace(context, () => withRemoteAccessTransition(async () => {
                const { filePath, check } = await captureRemoteConfigTarget(context, request);
                if (action === "change_password") {
                    const current = await readRemoteAccessConfig(filePath);
                    if (!current.enabled) {
                        throw new HttpError(409, "Remote access is currently turned off.", "remote_access_disabled");
                    }
                }
                const passwordHash = await hashPassword(password);
                await check(await realPathAllowingMissing(filePath));
                const previous = await readRemoteAccessConfig(filePath);
                if (action === "change_password" && !previous.enabled) {
                    throw new HttpError(409, "Remote access is currently turned off.", "remote_access_disabled");
                }
                await writeRemoteAccessConfig(filePath, { enabled: true, passwordHash }, check);
                try {
                    const listener = await syncListener(context, true, previous);
                    await store.revokeAll();
                    remoteListenSuppressed.delete(context);
                    return { enabled: true, hasPassword: true, sessions: [], ...listenerFields(listener) };
                } catch (error) {
                    // Roll back config.toml and listener state so a failed bind or session revocation
                    // never leaves remote access partially enabled or listening.
                    const previousEnabled = Boolean(previous.enabled && previous.passwordHash);
                    const restored = await writeRemoteAccessConfig(
                        filePath,
                        previousEnabled && previous.passwordHash
                            ? { enabled: true, passwordHash: previous.passwordHash }
                            : { enabled: false },
                        check,
                    ).then(() => true, () => false);
                    if (!restored) {
                        throw await turnOffAfterFailedRollback(filePath, check, previous);
                    }
                    const listen = previousEnabled && !remoteListenSuppressed.has(context);
                    await syncListener(context, listen, previous).catch(() => undefined);
                    throw error;
                }
            }), request);
        }),
        "/api/remote-access/sessions/revoke": jsonRoute(context, async (body, request) => {
            requireLocalDesktopRequest(request);
            const revokeAll = body.all === true;
            const sessionId = revokeAll ? undefined : body.id;
            if (!revokeAll && !isValidSessionId(sessionId)) {
                throw new HttpError(400, "Invalid session ID.", "invalid_session_id");
            }
            return withRemoteAccessTransition(async () => {
                if (revokeAll) {
                    await store.revokeAll();
                } else if (isValidSessionId(sessionId)) {
                    await store.revokeSession(sessionId);
                }
                const config = await loadRemoteAccessState(context);
                const sessions = config.enabled && config.passwordHash
                    ? await store.listSessions(passwordFingerprint(config.passwordHash))
                    : [];
                return {
                    sessions,
                    pendingRevocations: store.hasPendingRevocations(),
                    signOutAllNotDurable: store.hasSignOutAllNotDurable(),
                    sessionsUnreadable: store.activeStoreReadError() !== undefined,
                };
            });
        }),
    };
}
