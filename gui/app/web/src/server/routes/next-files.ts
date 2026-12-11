import { createHash, createHmac } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import { saveArtifact } from "../artifact-save.js";
import { artifactDisposition, artifactFilename, openCheckedArtifact, streamArtifact } from "../artifact-stream.js";
import { inlineType, systemOpenable } from "../../../../shared/artifact-type.js";
import { isOnlineOnlyPath } from "../cloud-offline.js";
import { HttpError } from "../errors.js";
import { json } from "../http.js";
import { requiredString } from "../request-bodies.js";
import { desktopJobServerAddress, openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { pickSavePath } from "../path-picker.js";
import { extractNamedCookies, type RemoteSessionSummary } from "../remote-access.js";
import { isHttpsRequest, isLocalDesktopRequest, remoteAccessSuppressedError, requireLocalDesktopRequest } from "../request-guard.js";
import { launchCheckedResultPath } from "../result-paths.js";
import { tokenMatches } from "../token-comparison.js";
import { sameViewerOutput } from "../viewer-scope.js";
import type { RequestHandlerContext } from "./context.js";
import { readBody } from "./json.js";
import { openPersonPhoto, sendOpenedPersonPhoto } from "./job-server.js";
import { checkFile, receiptFor, savedFallbackRoot, type FileRecord } from "./next-job-results.js";
import { isRemoteAccessSuppressed } from "./remote-access.js";
import { allowedPaths, readJobServerJSON, resolveBrowseSelection } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";

const prefix = "/api/next/files/";
const routePattern = /^\/api\/next\/files\/(?:jobs\/([A-Za-z0-9-]+)\/([A-Za-z0-9_-]{43})|library\/([a-f0-9]{64}))\/(view|download|open|reveal|save)$/;
const logPattern = /^\/api\/next\/files\/logs\/([A-Za-z0-9-]+)\/(download|save)$/;
const personPhotoPattern = /^\/api\/next\/people\/([a-f0-9]{32}|[a-f0-9]{64})\/photo$/;
const grantLifetime = 3600;
const cookieName = "wgse_file";
type LibraryEntry = { id: string; name: string; location?: string; size_bytes?: number; status?: string };
type LibrarySnapshot = {
    people: { removed?: boolean; files: LibraryEntry[] }[];
    unassigned: LibraryEntry[];
    unlisted?: LibraryEntry[];
};

export function isNextFilesPath(pathname: string) {
    return pathname.startsWith(prefix) || pathname === "/api/next/library" || personPhotoPattern.test(pathname);
}

function grantSignature(
    context: RequestHandlerContext,
    pathname: string,
    host: string | undefined,
    expiry: number,
    remoteSessionId = "",
) {
    return createHmac("sha256", context.apiToken)
        .update(JSON.stringify(["next-file", pathname, host, expiry, remoteSessionId]))
        .digest("base64url");
}

export function hasFileNavigationGrant(
    request: IncomingMessage,
    pathname: string,
    context: RequestHandlerContext,
    remoteSessionId = "",
) {
    if (request.method !== "GET" && request.method !== "HEAD") return false;
    const validRoute = remoteSessionId ? routePattern.test(pathname) : (routePattern.test(pathname) || logPattern.test(pathname));
    if (!validRoute || !/\/(?:view|download)$/.test(pathname)) return false;
    const values = extractNamedCookies(request.headers.cookie, cookieName);
    if (values.length !== 1) return false;
    const match = /^(\d{10})\.([A-Za-z0-9_-]{43})$/.exec(values[0] ?? "");
    if (!match) return false;
    const expires = Number(match[1]);
    return expires >= Math.floor(Date.now() / 1000) &&
        tokenMatches(match[2], grantSignature(context, pathname, request.headers.host, expires, remoteSessionId));
}

function grantNavigation(
    request: IncomingMessage,
    response: ServerResponse,
    pathname: string,
    context: RequestHandlerContext,
    remoteSession?: RemoteSessionSummary,
) {
    const nowSeconds = Math.floor(Date.now() / 1000);
    const sessionRemaining = remoteSession
        ? Math.max(1, Math.floor(Date.parse(remoteSession.expiresAt) / 1000) - nowSeconds)
        : grantLifetime;
    const lifetime = Math.min(grantLifetime, sessionRemaining);
    const expires = nowSeconds + lifetime;
    const grant = grantSignature(context, pathname, request.headers.host, expires, remoteSession?.id ?? "");
    const secure = isHttpsRequest(request) ? "; Secure" : "";
    // Top-level navigation cannot carry the API header. Scope the grant to one action and keep it out of the URL.
    response.setHeader("set-cookie", `${cookieName}=${expires}.${grant}; Path=${pathname}; Max-Age=${lifetime}; HttpOnly; SameSite=Strict${secure}`);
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
    if (found.status === "online_only") {
        throw new HttpError(409, `Make ${path.basename(found.location)} available on this device first.`);
    }
    return { path: found.location, ...(found.size_bytes === undefined ? {} : { size_bytes: found.size_bytes }) };
}

async function isOnlineOnlyArtifact(
    resolved: string,
    address: JobServerAddress,
    signal: AbortSignal,
    context: RequestHandlerContext,
    checkLibrary: boolean,
) {
    if (await isOnlineOnlyPath(resolved, { signal, checkOnlineOnly: context.isOnlineOnlyPath })) {
        return true;
    }
    if (!checkLibrary) return false;
    let snapshot: LibrarySnapshot;
    try {
        snapshot = await readJobServerJSON<LibrarySnapshot>(address, "/v1/library?include_unlisted=1", signal);
    } catch {
        return false;
    }
    const known = [
        ...(snapshot.people ?? []).flatMap(({ files }) => files),
        ...(snapshot.unassigned ?? []),
        ...(snapshot.unlisted ?? []),
    ];
    for (const candidate of known) {
        if (candidate.status === "online_only" && candidate.location &&
            await sameViewerOutput(candidate.location, resolved)) {
            return true;
        }
    }
    return false;
}

async function jobOutput(id: string, receipt: string, context: RequestHandlerContext, address: JobServerAddress,
    signal: AbortSignal, local: boolean) {
    const job = await readJobServerJSON<{
        id?: string; status?: string; result?: { outputs?: FileRecord[] }; output_fallback?: { destination?: unknown };
    }>(address, `/v1/jobs/${id}`, signal, local ? { "X-WGSE-Job-Inputs": "1" } : undefined);
    if (job.id !== id || job.status === "queued" || job.status === "running") return;
    const file = job.result?.outputs?.find((output) => receiptFor(context, id, output) === receipt);
    if (!file) return;
    const fallbackRoot = local && address.desktopToken === address.token ? await savedFallbackRoot(context.bundleRoot, job.output_fallback?.destination) : undefined;
    return { file, fallbackRoot };
}

export async function serveNextFiles(
    request: IncomingMessage,
    response: ServerResponse,
    url: URL,
    context: RequestHandlerContext,
    remoteSession: RemoteSessionSummary | undefined,
    desktopOutput: boolean,
) {
    const match = routePattern.exec(url.pathname);
    const [, logId, logAction] = logPattern.exec(url.pathname) ?? [];
    const [, photoPersonId] = personPhotoPattern.exec(url.pathname) ?? [];
    const library = url.pathname === "/api/next/library";
    const allowedUrl = photoPersonId ? request.url?.split("?", 1)[0] === url.pathname : request.url === url.pathname;
    if (context.manifest.id !== "wgs-extract" || !allowedUrl || (!library && !match && !logId && !photoPersonId)) {
        throw new HttpError(404, "Not found");
    }
    const [, jobId, receipt, libraryId, action] = match ?? [];
    const save = action === "save" || logAction === "save";
    const native = action === "open" || action === "reveal" || save;
    const prepare = request.method === "POST";
    if (native || logId) requireLocalDesktopRequest(request);
    if ((library && request.method !== "GET") || (photoPersonId && request.method !== "GET" && request.method !== "HEAD") ||
        (native && !prepare) || (!prepare && request.method !== "HEAD" && request.method !== "GET")) {
        throw new HttpError(405, "Method not allowed.");
    }
    const bodyPresent = request.headers["transfer-encoding"] ||
        (request.headers["content-length"] !== undefined && request.headers["content-length"] !== "0");
    const picker = context.nativePicker;
    const browserSave = save && !picker;
    if (bodyPresent && !browserSave) throw new HttpError(400, "File requests do not accept a body.");
    const destinationRequest = bodyPresent ? await readBody(request, context) : undefined;
    if (remoteSession && !library && !photoPersonId && !prepare && extractNamedCookies(request.headers.cookie, cookieName).length > 0 &&
        !hasFileNavigationGrant(request, url.pathname, context, remoteSession.id)) {
        throw new HttpError(401, "Missing or invalid file navigation grant.", "unauthorized");
    }
    const controller = new AbortController();
    const disconnect = () => controller.abort();
    response.once("close", disconnect);
    if (response.destroyed) disconnect();
    try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
        const checked = await withCurrentWorkspace(context, async () => {
            const server = context.jobServer;
            const address = library || photoPersonId ? await server?.address().catch(() => undefined) : server?.activeAddress();
            if (!address || context.jobServer !== server || context.setupContextChanging) {
                throw new HttpError(503, "Job server unavailable.");
            }
            const ensureCurrentJobServer = () => {
                if (context.jobServer !== server || context.setupContextChanging || server?.activeAddress() !== address) {
                    throw new HttpError(409, "The job server changed. Refresh and try again.");
                }
            };
            const choose = async (filename: string) => {
                if (picker) {
                    const destination = await pickSavePath(picker, artifactFilename(filename), controller.signal);
                    controller.signal.throwIfAborted();
                    return destination;
                }
                if (!destinationRequest) {
                    json(response, { picker: "browse", filename: artifactFilename(filename) });
                    return;
                }
                const name = requiredString(destinationRequest, "filename");
                if (artifactFilename(name) !== name || /[. ]$/.test(name) ||
                    /^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:[ .]|$)/i.test(name)) {
                    throw new HttpError(400, "Invalid save file name.");
                }
                const folder = await resolveBrowseSelection(address, destinationRequest.folder, "directory", signal);
                return path.join(folder, name);
            };
            const local = isLocalDesktopRequest(request);
            const scopedAddress = desktopOutput ? desktopJobServerAddress(address) : address;
            if (library) {
                const { people, unassigned } = await readJobServerJSON<LibrarySnapshot>(scopedAddress, "/v1/library", signal);
                if (remoteSession && isRemoteAccessSuppressed(context)) throw remoteAccessSuppressedError();
                json(response, { people, unassigned });
                return;
            }
            if (photoPersonId) {
                // Forward only the cache-busting version and allowlisted thumbnail size,
                // never other query parameters the CLI may accept later.
                const parts: string[] = [];
                const version = url.searchParams.get("v");
                if (version !== null) parts.push(`v=${encodeURIComponent(version)}`);
                const size = url.searchParams.get("size");
                if (size === "64" || size === "256") parts.push(`size=${size}`);
                const query = parts.length > 0 ? `?${parts.join("&")}` : "";
                const photo = await openPersonPhoto(
                    request, request.method ?? "GET",
                    `/v1/library/people/${photoPersonId}/photo${query}`,
                    address, controller.signal, signal,
                );
                return { kind: "photo" as const, photo };
            }
            if (logId) {
                if (save) {
                    const { log: probe } = await openRawLog(logId, address, request, signal);
                    probe.destroy();
                    const destination = await choose(`${logId}.log`);
                    if (!destination) return picker ? json(response, { cancelled: true }) : undefined;
                    ensureCurrentJobServer();
                    const { log } = await openRawLog(logId, address, request, controller.signal, true);
                    try {
                        await saveArtifact(destination, log, controller.signal, browserSave);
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
            const saved = jobId && receipt ? await jobOutput(jobId, receipt, context, scopedAddress, signal, local) : undefined;
            const file = libraryId ? await libraryEntry(libraryId, address, signal) : saved?.file;
            if (!file) throw new HttpError(404, "No saved file matches this entry.");
            const roots = await allowedPaths(address, signal);
            if (saved?.fallbackRoot) roots.push(saved.fallbackRoot);
            const checked = await checkFile(file, roots);
            if (checked.state === "changed") throw new HttpError(409, "The file changed. Refresh and try again.");
            if (checked.state === "denied") throw new HttpError(403, "This file is not available in the allowed folders.");
            if (checked.state !== "available") throw new HttpError(404, "This saved file is no longer available.");
            if (await isOnlineOnlyArtifact(checked.resolved, address, signal, context, !libraryId)) {
                throw new HttpError(409, `Make ${path.basename(checked.resolved)} available on this device first.`);
            }
            if (save) {
                const destination = await choose(path.basename(file.path));
                if (!destination) return picker ? json(response, { cancelled: true }) : undefined;
                ensureCurrentJobServer();
                const rechecked = await checkFile(file, roots);
                if (rechecked.state !== "available") throw new HttpError(409, "The saved file changed.");
                // The native picker may have been open long enough for another eviction.
                const recheckSignal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                if (await isOnlineOnlyArtifact(rechecked.resolved, address, recheckSignal, context, true)) {
                    throw new HttpError(409, `Make ${path.basename(rechecked.resolved)} available on this device first.`);
                }
                const handle = await openCheckedArtifact(checked.resolved, checked.identity);
                const source = handle.createReadStream();
                try {
                    await saveArtifact(destination, source, controller.signal, browserSave);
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
                if (remoteSession && isRemoteAccessSuppressed(context)) throw remoteAccessSuppressedError();
                return grantNavigation(request, response, url.pathname, context, remoteSession);
            }
            return { ...checked, kind: "file" as const, contentType, name: path.basename(file.path) };
        }, request);
        if (checked?.kind === "photo") {
            const suppressed = Boolean(remoteSession && isRemoteAccessSuppressed(context));
            if (response.destroyed || suppressed) {
                checked.photo.upstream.destroy();
                if (!response.destroyed) throw remoteAccessSuppressedError();
                return;
            }
            await sendOpenedPersonPhoto(checked.photo, response, controller.signal);
        } else if (checked?.kind === "log") {
            const { log, status, logId } = checked;
            if (response.destroyed) {
                log.destroy();
                return;
            }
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
        } else if (checked?.kind === "file") {
            if (response.destroyed) return;
            if (remoteSession && isRemoteAccessSuppressed(context)) throw remoteAccessSuppressedError();
            await streamArtifact(request, response, checked.resolved, checked.identity,
                checked.contentType, action === "view", checked.name,
                remoteSession ? () => isRemoteAccessSuppressed(context) : undefined);
        }
    } finally {
        response.off("close", disconnect);
    }
}
