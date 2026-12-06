import { createHash, createHmac } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import { saveArtifact } from "../artifact-save.js";
import { artifactDisposition, artifactFilename, openCheckedArtifact, streamArtifact } from "../artifact-stream.js";
import { inlineType, systemOpenable } from "../../../../shared/artifact-type.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { pickSavePath } from "../path-picker.js";
import {
    attachPhoneSession, extractCookieValue, isEncryptedRequest, phoneAuthError, phonePermissionError,
    phoneSecretFor, phoneSessionFor,
} from "../phone-access.js";
import { requireLocalDesktopRequest } from "../request-guard.js";
import { launchCheckedResultPath } from "../result-paths.js";
import { tokenMatches } from "../token-comparison.js";
import type { RequestHandlerContext } from "./context.js";
import { checkFile, receiptFor, type FileRecord } from "./next-job-results.js";
import { allowedPaths, readJobServerJSON } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";

const prefix = "/api/next/files/";
const routePattern = /^\/api\/next\/files\/(?:jobs\/([A-Za-z0-9-]+)\/([A-Za-z0-9_-]{43})|library\/([a-f0-9]{64}))\/(view|download|open|reveal|save)$/;
const logPattern = /^\/api\/next\/files\/logs\/([A-Za-z0-9-]+)\/(download|save)$/;
const grantLifetime = 3600;
const cookieName = "wgse_file";
type LibraryEntry = { id: string; name: string; location?: string; size_bytes?: number; status?: string };
type LibrarySnapshot = { people: { removed?: boolean; files: LibraryEntry[] }[]; unassigned: LibraryEntry[] };

export function isNextFilesPath(pathname: string) {
    return pathname.startsWith(prefix) || pathname === "/api/next/library";
}

function grantSignature(context: RequestHandlerContext, pathname: string, host: string | undefined, expiry: number) {
    return createHmac("sha256", context.apiToken).update(JSON.stringify(["next-file", pathname, host, expiry])).digest("base64url");
}

function phoneGrantSignature(
    context: RequestHandlerContext, sessionId: string, secret: string,
    pathname: string, host: string | undefined, expiry: number,
) {
    return createHmac("sha256", context.apiToken)
        .update(JSON.stringify(["next-file-phone", sessionId, secret, pathname, host, expiry]))
        .digest("base64url");
}

function currentEpochSeconds(context: RequestHandlerContext) {
    return Math.floor((context.phoneAccess?.currentTime() ?? Date.now()) / 1000);
}

export function hasFileNavigationGrant(request: IncomingMessage, pathname: string, context: RequestHandlerContext) {
    if (request.method !== "GET" && request.method !== "HEAD") return false;
    const fileMatch = routePattern.exec(pathname);
    const logMatch = logPattern.exec(pathname);
    if ((!fileMatch && !logMatch) || !/\/(?:view|download)$/.test(pathname)) return false;
    const rawCookie = extractCookieValue(request, cookieName);
    if (typeof rawCookie !== "string") return false;
    const desktopMatch = /^(\d{10})\.([A-Za-z0-9_-]{43})$/.exec(rawCookie);
    if (desktopMatch) {
        const expires = Number(desktopMatch[1]);
        return expires >= Math.floor(Date.now() / 1000) &&
            tokenMatches(desktopMatch[2], grantSignature(context, pathname, request.headers.host, expires));
    }
    const phoneMatch = /^(\d{10})\.([A-Za-z0-9_-]{32})\.([A-Za-z0-9_-]{43})$/.exec(rawCookie);
    if (!phoneMatch || !fileMatch || !context.phoneAccess) return false;
    const action = fileMatch[4];
    if (action !== "view" && action !== "download") return false;
    const expires = Number(phoneMatch[1]);
    const sessionId = phoneMatch[2];
    const suppliedMac = phoneMatch[3];
    const record = sessionId ? context.phoneAccess.lookupForGrant(sessionId) : undefined;
    if (!record || !sessionId) return false;
    const expectedMac = phoneGrantSignature(context, sessionId, record.secret, pathname, request.headers.host, expires);
    // Validate the HMAC before inspecting revocation/expiry to avoid status oracles.
    if (!tokenMatches(suppliedMac, expectedMac)) return false;
    if (record.status === "revoked") throw phoneAuthError("revoked");
    if (record.status === "expired" || expires < currentEpochSeconds(context)) throw phoneAuthError("expired");
    if (action === "view" && !record.session.permissions.viewResults) throw phonePermissionError("view");
    if (action === "download" && !record.session.permissions.downloadResults) throw phonePermissionError("download");
    context.phoneAccess.touch(sessionId);
    attachPhoneSession(request, record.session, record.secret);
    return true;
}

function grantNavigation(request: IncomingMessage, response: ServerResponse, pathname: string, context: RequestHandlerContext) {
    const secure = isEncryptedRequest(request) ? "; Secure" : "";
    const phone = phoneSessionFor(request);
    const phoneSecret = phoneSecretFor(request);
    if (phone && phoneSecret) {
        const nowSeconds = currentEpochSeconds(context);
        const sessionExpiry = Math.floor(phone.expiresAt / 1000);
        const expires = Math.min(nowSeconds + grantLifetime, sessionExpiry);
        if (expires <= nowSeconds) throw phoneAuthError("expired");
        const maxAge = Math.max(1, expires - nowSeconds);
        const grant = phoneGrantSignature(context, phone.id, phoneSecret, pathname, request.headers.host, expires);
        response.setHeader(
            "set-cookie",
            `${cookieName}=${expires}.${phone.id}.${grant}; Path=${pathname}; Max-Age=${maxAge}; HttpOnly; SameSite=Strict${secure}`,
        );
        response.setHeader("cache-control", "no-store");
        json(response, { ok: true });
        return;
    }
    const expires = Math.floor(Date.now() / 1000) + grantLifetime;
    const grant = grantSignature(context, pathname, request.headers.host, expires);
    // Top-level navigation cannot carry the API header. Scope the grant to one action and keep it out of the URL.
    response.setHeader("set-cookie", `${cookieName}=${expires}.${grant}; Path=${pathname}; Max-Age=${grantLifetime}; HttpOnly; SameSite=Strict${secure}`);
    response.setHeader("cache-control", "no-store");
    json(response, { ok: true });
}

async function openRawLog(id: string, address: JobServerAddress, request: IncomingMessage, signal: AbortSignal, save = false) {
    const headers: Record<string, string> = {};
    for (const name of ["range", "if-range"]) {
        const value = request.headers[name];
        if (!save && typeof value === "string" && value.length <= 128) headers[name] = value;
    }
    const log = await openJobServerResponse(address, save || request.method === "GET" ? "GET" : "HEAD",
        `/v1/jobs/${id}/log?raw=1`, headers, undefined, signal).catch(() => {
        throw new HttpError(502, "Could not read the saved job log.");
    });
    const status = log.statusCode ?? 502;
    if (![200, 206, 416].includes(status) || log.headers["content-type"] !== "application/octet-stream") {
        log.destroy();
        throw new HttpError([403, 404].includes(status) ? status : 502, "Could not read the saved job log.");
    }
    return { log, status };
}

async function libraryEntry(id: string, address: JobServerAddress, signal: AbortSignal) {
    // The local CLI exposes canonical locations only in its management snapshot.
    // Never use the unlisted collection for a browser file action.
    const { people, unassigned } = await readJobServerJSON<LibrarySnapshot>(
        address, "/v1/library?include_unlisted=1", signal,
    );
    const found = unassigned.find((file) => file.id === id) ??
        people.filter(({ removed }) => !removed).flatMap(({ files }) => files).find((file) => file.id === id);
    if (!found?.location || found.status === "being_made" ||
        createHash("sha256").update(found.location).digest("hex") !== id) return;
    return { path: found.location, ...(found.size_bytes === undefined ? {} : { size_bytes: found.size_bytes }) };
}

async function jobOutput(id: string, receipt: string, context: RequestHandlerContext, address: JobServerAddress, signal: AbortSignal) {
    const job = await readJobServerJSON<{ id?: string; status?: string; result?: { outputs?: FileRecord[] } }>(
        address, `/v1/jobs/${id}`, signal,
    );
    if (job.id !== id || job.status === "queued" || job.status === "running") return;
    return job.result?.outputs?.find((output) => receiptFor(context, id, output) === receipt);
}

export async function serveNextFiles(request: IncomingMessage, response: ServerResponse, url: URL, context: RequestHandlerContext) {
    const match = routePattern.exec(url.pathname);
    const [, logId, logAction] = logPattern.exec(url.pathname) ?? [];
    const library = url.pathname === "/api/next/library";
    if (context.manifest.id !== "wgs-extract" || request.url !== url.pathname || (!library && !match && !logId)) {
        throw new HttpError(404, "Not found");
    }
    if (request.headers["transfer-encoding"] ||
        (request.headers["content-length"] !== undefined && request.headers["content-length"] !== "0")) {
        throw new HttpError(400, "File requests do not accept a body.");
    }
    const [, jobId, receipt, libraryId, action] = match ?? [];
    const save = action === "save" || logAction === "save";
    const native = action === "open" || action === "reveal" || save;
    const prepare = request.method === "POST";
    if (native || logId) requireLocalDesktopRequest(request);
    const phone = phoneSessionFor(request);
    if (phone && (action === "view" || action === "download")) {
        if (action === "view" && !phone.permissions.viewResults) throw phonePermissionError("view");
        if (action === "download" && !phone.permissions.downloadResults) throw phonePermissionError("download");
    }
    if ((library && request.method !== "GET") || (native && !prepare) ||
        (!prepare && request.method !== "HEAD" && request.method !== "GET")) throw new HttpError(405, "Method not allowed.");
    const controller = new AbortController();
    const disconnect = () => controller.abort();
    response.once("close", disconnect);
    try {
        const picker = context.nativePicker;
        if (save && !picker) throw new HttpError(404, "Native Save As is not available.");
        const choose = async (filename: string) => {
            if (!picker) throw new HttpError(404, "Native Save As is not available.");
            const destination = await pickSavePath(picker, artifactFilename(filename), controller.signal);
            controller.signal.throwIfAborted();
            return destination;
        };
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
        const checked = await withCurrentWorkspace(context, async () => {
            const server = context.jobServer;
            const address = library ? await server?.address().catch(() => undefined) : server?.activeAddress();
            if (!address || context.jobServer !== server || context.setupContextChanging) {
                throw new HttpError(503, "Job server unavailable.");
            }
            const ensureCurrentJobServer = () => {
                if (context.jobServer !== server || context.setupContextChanging || server?.activeAddress() !== address) {
                    throw new HttpError(409, "The job server changed. Refresh and try again.");
                }
            };
            if (library) {
                const { people, unassigned } = await readJobServerJSON<LibrarySnapshot>(address, "/v1/library", signal);
                json(response, { people, unassigned });
                return;
            }
            if (logId) {
                if (save) {
                    const { log: probe } = await openRawLog(logId, address, request, signal);
                    probe.destroy();
                    const destination = await choose(`${logId}.log`);
                    if (!destination) return json(response, { cancelled: true });
                    ensureCurrentJobServer();
                    const { log } = await openRawLog(logId, address, request, controller.signal, true);
                    try {
                        await saveArtifact(destination, log, controller.signal);
                    } finally {
                        log.destroy();
                    }
                    response.setHeader("cache-control", "no-store");
                    return json(response, { ok: true });
                }
                const { log, status } = await openRawLog(logId, address, request, controller.signal);
                if (prepare) {
                    log.resume();
                    return grantNavigation(request, response, url.pathname, context);
                }
                return { kind: "log" as const, log, status, logId };
            }
            const file = libraryId ? await libraryEntry(libraryId, address, signal)
                : jobId && receipt ? await jobOutput(jobId, receipt, context, address, signal) : undefined;
            if (!file) throw new HttpError(404, "No saved file matches this entry.");
            const roots = await allowedPaths(address, signal);
            const checked = await checkFile(file, roots);
            if (checked.state === "changed") throw new HttpError(409, "The file changed. Refresh and try again.");
            if (checked.state === "denied") throw new HttpError(403, "This file is not available in the allowed folders.");
            if (checked.state !== "available") throw new HttpError(404, "This saved file is no longer available.");
            if (save) {
                const destination = await choose(path.basename(file.path));
                if (!destination) return json(response, { cancelled: true });
                ensureCurrentJobServer();
                if ((await checkFile(file, roots)).state !== "available") throw new HttpError(409, "The saved file changed.");
                const handle = await openCheckedArtifact(checked.resolved, checked.identity);
                const source = handle.createReadStream();
                try {
                    await saveArtifact(destination, source, controller.signal);
                } finally {
                    source.destroy();
                    await handle.close();
                }
                return json(response, { ok: true });
            }
            const contentType = action === "view" ? inlineType(file.path, Number(checked.identity.size)) : "application/octet-stream";
            if (!contentType) throw new HttpError(415, "Download this file instead of opening it in the browser.");
            if (native) {
                if (action === "open" && !systemOpenable(file.path)) {
                    throw new HttpError(415, "This file has no supported system file action.");
                }
                await launchCheckedResultPath(checked.resolved, action === "reveal", context.runProcess, context.bundleRoot);
                json(response, { ok: true });
                return;
            }
            if (prepare) {
                return grantNavigation(request, response, url.pathname, context);
            }
            return { ...checked, kind: "file" as const, contentType, name: path.basename(file.path) };
        }, request);
        if (checked?.kind === "log") {
            const { log, status, logId } = checked;
            for (const header of ["accept-ranges", "content-range", "content-length", "etag"]) {
                const value = log.headers[header];
                if (value !== undefined) response.setHeader(header, value);
            }
            response.writeHead(status, {
                "content-type": "application/octet-stream",
                "content-disposition": artifactDisposition("attachment", `${logId}.log`),
                "cache-control": "no-store",
            });
            await pipeline(log, response);
        } else if (checked?.kind === "file") await streamArtifact(request, response, checked.resolved, checked.identity,
            checked.contentType, action === "view", checked.name);
    } finally {
        response.off("close", disconnect);
    }
}
