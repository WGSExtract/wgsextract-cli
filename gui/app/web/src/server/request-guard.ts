import { randomBytes } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import { HttpError } from "./errors.js";
import { isNumericLoopback } from "./local-job-server-url.js";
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
    if (origin != null && origin.toLowerCase() !== `http://${host.toLowerCase()}`) {
        throw new HttpError(403, "Cross-origin requests are not allowed.", "bad_origin");
    }
    if (!pathname.startsWith("/api/") && !isJobServerBridgePath(pathname)) {
        return;
    }
    const supplied = request.headers[apiTokenHeader];
    if (!tokenMatches(supplied, options.apiToken) && !(supplied === undefined && options.allowNavigation?.())) {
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

export function isJobServerBridgePath(pathname: string) {
    return pathname === "/v1" || pathname.startsWith("/v1/");
}

export function hasLoopbackRequestHost(request: IncomingMessage) {
    return allowedHosts(request, []).has(request.headers.host?.toLowerCase() ?? "");
}

export function isLocalDesktopRequest(request: IncomingMessage) {
    return hasLoopbackRequestHost(request) &&
        isNumericLoopback(request.socket.remoteAddress?.replace(/^::ffff:/i, "") ?? "") &&
        isNumericLoopback(request.socket.localAddress?.replace(/^::ffff:/i, "") ?? "");
}

export function requireLocalDesktopRequest(request: IncomingMessage) {
    if (!isLocalDesktopRequest(request)) throw new HttpError(403, "This action is only available on this computer.");
}

function allowedHosts(request: IncomingMessage, hostnames: string[]) {
    const port = request.socket.localPort;
    return new Set([...loopbackHostnames, ...hostnames].map((hostname) => `${hostname.toLowerCase()}:${port}`));
}

function mediaType(value: string | undefined) {
    return (value ?? "").split(";", 1)[0]?.trim().toLowerCase();
}
