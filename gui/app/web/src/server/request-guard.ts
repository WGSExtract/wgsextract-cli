import { randomBytes } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import { HttpError } from "./errors.js";
import { isNumericLoopback } from "./local-job-server-url.js";
import { hasSessionCookie, isRemoteSessionAllowedRoute, type RemoteSessionSummary } from "./remote-access.js";
import { tokenMatches } from "./token-comparison.js";

export const apiTokenHeader = "x-gfc-token";
const apiTokenEnvironmentKey = "GFC_API_TOKEN";
const minimumTokenLength = 32;
const loopbackHostnames = ["127.0.0.1", "localhost", "[::1]"];
const personPhotoUploadPath = /^\/v1\/library\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})\/photo$/;

export const allowedPhotoMediaTypes = new Set([
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
    "image/heic",
    "image/heif",
]);

const remoteListenerRequests = new WeakSet<IncomingMessage>();

/** Marks a request that arrived on the dedicated remote-access listener. */
export function markRemoteListenerRequest(request: IncomingMessage): void {
    remoteListenerRequests.add(request);
}

/** True when a request arrived on the dedicated remote-access listener. */
export function isRemoteListenerRequest(request: IncomingMessage): boolean {
    return remoteListenerRequests.has(request);
}

/** True when any reverse-proxy forwarding header (Forwarded or X-Forwarded-*) is present. */
export function hasForwardedHeaders(request: Pick<IncomingMessage, "headers">): boolean {
    const headers = request.headers;
    if (!headers) return false;
    return Object.keys(headers).some((name) => {
        const lower = name.toLowerCase();
        return (lower === "forwarded" || lower.startsWith("x-forwarded-")) && headers[name] !== undefined;
    });
}

export const contentSecurityPolicy = [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self'",
    "frame-src 'self'",
    // Tauri IPC uses the ipc: scheme (or http://ipc.localhost on Windows).
    "connect-src 'self' ipc: http://ipc.localhost",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
    "object-src 'none'",
].join("; ");

/** Takes the launcher-provided token from the environment (so child commands never inherit it) or makes one. */
export function takeApiToken(environment: NodeJS.ProcessEnv = process.env): string {
    const provided = environment[apiTokenEnvironmentKey]?.trim();
    delete environment[apiTokenEnvironmentKey];
    if (provided == null || provided === "") {
        return randomBytes(32).toString("base64url");
    }
    if (provided.length < minimumTokenLength || !/^[A-Za-z0-9_-]+$/.test(provided)) {
        throw new Error(`${apiTokenEnvironmentKey} must be at least ${minimumTokenLength} URL-safe characters.`);
    }
    return provided;
}

export function applySecurityHeaders(response: ServerResponse) {
    response.setHeader("content-security-policy", contentSecurityPolicy);
    response.setHeader("x-content-type-options", "nosniff");
    response.setHeader("referrer-policy", "no-referrer");
    response.setHeader("cross-origin-resource-policy", "same-origin");
    response.setHeader("cross-origin-opener-policy", "same-origin");
}

export interface RequestGuardOptions {
    apiToken: string;
    /** Extra hostnames the server was explicitly bound to, besides the loopback names. */
    hostnames?: string[];
    allowNavigation?: () => boolean;
    allowPublicAuth?: boolean;
    remoteSession?: RemoteSessionSummary | undefined;
    /** A failed rollback suppressed remote access, so session-cookie API requests are refused. */
    remoteAccessSuppressed?: boolean;
}

export function remoteAccessSuppressedError(): HttpError {
    return new HttpError(
        403,
        "Remote access is paused until it is turned on again in Settings on the computer running WGS Extract.",
        "remote_access_suppressed",
    );
}

/**
 * Throws an HttpError unless the request comes from our own page (or launcher) on this exact origin.
 * The page reads the API token from the served index.html, which a cross-origin page cannot read, and a
 * DNS-rebinding page cannot load because its Host header does not match.
 */
export function guardRequest(request: IncomingMessage, pathname: string, options: RequestGuardOptions) {
    const host = request.headers.host ?? "";
    if (!allowedHosts(request, options.hostnames ?? []).has(host.toLowerCase())) {
        throw new HttpError(403, "Request host is not allowed.", "bad_host");
    }
    const origin = request.headers.origin;
    const expectedOrigin = `${isHttpsRequest(request) ? "https" : "http"}://${host.toLowerCase()}`;
    if (origin != null && origin.toLowerCase() !== expectedOrigin) {
        throw new HttpError(403, "Cross-origin requests are not allowed.", "bad_origin");
    }
    if (!pathname.startsWith("/api/") && !isJobServerBridgePath(pathname)) {
        return;
    }
    const supplied = request.headers[apiTokenHeader];
    if (supplied !== undefined) {
        if (isRemoteListenerRequest(request) || hasForwardedHeaders(request) || !tokenMatches(supplied, options.apiToken)) {
            throw new HttpError(401, "Missing or invalid API token.", "unauthorized");
        }
    } else if (options.allowPublicAuth) {
        // Public remote-access auth endpoints still require Host, Origin, and JSON Content-Type checks.
    } else if (options.remoteAccessSuppressed && hasRemoteSessionCookie(request)) {
        throw remoteAccessSuppressedError();
    } else if (options.remoteSession) {
        if (!isRemoteSessionAllowedRoute(request.method ?? "GET", pathname)) {
            throw new HttpError(403, "This action is not allowed from a remote session.", "remote_forbidden");
        }
    } else if (!options.allowNavigation?.()) {
        throw new HttpError(401, "Missing or invalid API token.", "unauthorized");
    }
    if (request.method === "POST") {
        const type = mediaType(request.headers["content-type"]);
        if (personPhotoUploadPath.test(pathname)) {
            if (!type || (type !== "application/octet-stream" && !allowedPhotoMediaTypes.has(type))) {
                throw new HttpError(415, "Photo uploads must use a supported image Content-Type.", "unsupported_media_type");
            }
        } else if (type !== "application/json") {
            throw new HttpError(415, "API requests must use Content-Type: application/json.", "unsupported_media_type");
        }
    }
}

export function isHttpsRequest(request: IncomingMessage): boolean {
    if ("encrypted" in request.socket && Boolean((request.socket as { encrypted?: boolean }).encrypted)) {
        return true;
    }
    const remoteAddress = request.socket.remoteAddress?.replace(/^::ffff:/i, "") ?? "";
    if (isNumericLoopback(remoteAddress)) {
        const forwardedProto = request.headers?.["x-forwarded-proto"];
        const firstProto = Array.isArray(forwardedProto) ? forwardedProto[0] : forwardedProto;
        const proto = (firstProto ?? "").split(",", 1)[0]?.trim().toLowerCase();
        if (proto === "https") return true;
        const forwarded = request.headers?.forwarded;
        const firstForwarded = Array.isArray(forwarded) ? forwarded[0] : forwarded;
        if (firstForwarded && /(?:^|[;,\s])proto="?https"?(?:$|[;,\s])/i.test(firstForwarded)) {
            return true;
        }
    }
    return false;
}

export function isJobServerBridgePath(pathname: string) {
    return pathname === "/v1" || pathname.startsWith("/v1/");
}

export function hasLoopbackRequestHost(request: IncomingMessage) {
    return allowedHosts(request, []).has(request.headers.host?.toLowerCase() ?? "");
}

export function isLocalDesktopRequest(request: IncomingMessage) {
    if (isRemoteListenerRequest(request) || hasForwardedHeaders(request)) {
        return false;
    }
    return hasLoopbackRequestHost(request) &&
        isNumericLoopback(request.socket.remoteAddress?.replace(/^::ffff:/i, "") ?? "") &&
        isNumericLoopback(request.socket.localAddress?.replace(/^::ffff:/i, "") ?? "");
}

/**
 * True when a request carries a `wgse_session` cookie on non-desktop traffic
 * (remote listener, forwarded proxy traffic, or non-loopback host/socket).
 * Browser cookies are port-agnostic across 127.0.0.1/localhost (RFC 6265 §8.5),
 * so a cookie from another port must not classify loopback desktop traffic as remote.
 */
export function hasRemoteSessionCookie(request: IncomingMessage): boolean {
    return !isLocalDesktopRequest(request) && hasSessionCookie(request);
}

/** True only for trusted loopback desktop requests (never remote-listener, forwarded, or non-loopback traffic). */
export function isTrustedDesktopRequest(request: IncomingMessage) {
    return !isRemoteListenerRequest(request) && !hasForwardedHeaders(request) && isLocalDesktopRequest(request);
}

export function requireLocalDesktopRequest(request: IncomingMessage) {
    if (!isLocalDesktopRequest(request)) throw new HttpError(403, "This action is only available on this computer.");
}

function hasExplicitPort(hostname: string) {
    return hostname.startsWith("[") ? /\]:\d+$/.test(hostname) : /:\d+$/.test(hostname);
}

function allowedHosts(request: IncomingMessage, hostnames: string[]) {
    const port = request.socket.localPort;
    const https = isHttpsRequest(request);
    const allowed = new Set(loopbackHostnames.map((hostname) => `${hostname.toLowerCase()}:${port}`));
    if (!https && port === 80) {
        for (const hostname of loopbackHostnames) allowed.add(hostname.toLowerCase());
    }
    for (const raw of hostnames) {
        const hostname = raw.toLowerCase();
        if (hasExplicitPort(hostname)) {
            allowed.add(hostname);
        } else {
            allowed.add(`${hostname}:${port}`);
            if (https || port === 80) allowed.add(hostname);
        }
    }
    return allowed;
}

function mediaType(value: string | undefined) {
    return (value ?? "").split(";", 1)[0]?.trim().toLowerCase();
}
