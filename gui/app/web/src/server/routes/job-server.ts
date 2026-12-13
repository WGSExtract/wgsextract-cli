import type { IncomingMessage, ServerResponse } from "node:http";
import { pipeline } from "node:stream/promises";
import { defaultPolicy } from "../../../../shared/policy.js";
import { HttpError } from "../errors.js";
import { json, readJSONBody } from "../http.js";
import { withJobSubmission } from "../job-admission-gate.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { allowedPhotoMediaTypes, isLocalDesktopRequest } from "../request-guard.js";
import { requestObject } from "../request-bodies.js";
import type { RequestHandlerContext } from "./context.js";
import { guardedRerun, jobRerunRoute } from "./job-rerun.js";
import { artifactRoute, browsePicker, savedArtifact } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";
import { onWorkspaceMoveStart } from "../workspace-activity.js";

const operation = /^\/v1\/ops\/[a-z0-9-]+(?:\/[a-z0-9-]+)*$/;
const job = /^\/v1\/jobs\/[A-Za-z0-9-]+$/;
const eventStream = /^\/v1\/jobs\/[A-Za-z0-9-]+\/events$/;
const workingCopy = /^\/v1\/working-copies\/[a-f0-9]{64}$/;
const workingCopies = "/v1/working-copies";
const jobHistoryEntry = /^\/v1\/job-history\/[A-Za-z0-9-]+$/;
const jobHistoryRemove = "/v1/job-history/remove";
const alternateOutput = /^\/v1\/jobs\/[A-Za-z0-9-]+\/alternate-output$/;
const libraryPersonEdit = /^\/v1\/library\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})(?:\/(?:remove|primary))?$/;
const libraryPersonPhoto = /^\/v1\/library\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})\/photo$/;
const libraryRemovableOutputs = /^\/v1\/library\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})\/removable-outputs$/;
const libraryVisibility = /^\/v1\/library\/files\/[a-f0-9]{64}\/(?:visibility|origin|person)$/;
const libraryFilesVisibility = "/v1/library/files/visibility";
const libraryFilesOrigin = "/v1/library/files/origin";
const librarySuggest = "/v1/library/suggest";
const libraryDeepScan = /^\/v1\/library\/scan\/[a-f0-9]{32}$/;
const photoMaxBodyBytes = defaultPolicy().limits.person_photo.max_bytes;
const reads = new Set([
    "/v1/ops", "/v1/system", "/v1/library", "/v1/disks", "/v1/browse", "/v1/jobs", "/v1/manifest", "/v1/job-history",
    workingCopies,
]);
const posts = new Set([
    "/v1/estimate", "/v1/jobs/analysis-batch", jobHistoryRemove,
    "/v1/library/register", "/v1/library/scan", "/v1/library/import",
    "/v1/library/people", librarySuggest, libraryFilesVisibility, libraryFilesOrigin,
]);
const verifyConversion = "/v1/ops/bam/verify-conversion";
const removeSource = "/v1/ops/bam/remove-source";
const responseTypes = new Set(["application/json", "text/event-stream", "text/plain"]);

function isAllowed(method: string, pathname: string) {
    // Enumerate the conversion follow-ups explicitly. The authenticated CLI
    // still checks the opt-in, confirmation and receipt before any move.
    if (pathname === verifyConversion || pathname === removeSource) return method === "GET" || method === "POST";
    if (libraryPersonPhoto.test(pathname)) return method === "GET" || method === "HEAD" || method === "POST" || method === "DELETE";
    if (method === "GET") return reads.has(pathname) || operation.test(pathname) || job.test(pathname) || artifactRoute.test(pathname)
        || eventStream.test(pathname) || /^\/v1\/jobs\/[A-Za-z0-9-]+\/log$/.test(pathname) || libraryRemovableOutputs.test(pathname)
        || libraryDeepScan.test(pathname);
    if (method === "POST") return posts.has(pathname) || operation.test(pathname) || jobRerunRoute.test(pathname)
        || alternateOutput.test(pathname) || libraryPersonEdit.test(pathname) || libraryVisibility.test(pathname);
    return method === "DELETE" && (
        job.test(pathname) || pathname === librarySuggest || workingCopy.test(pathname) || jobHistoryEntry.test(pathname)
        || libraryDeepScan.test(pathname)
    );
}

function usesJobAdmissionGate(method: string, pathname: string) {
    return method === "POST" && (
        operation.test(pathname) ||
        pathname === "/v1/jobs/analysis-batch" ||
        pathname === librarySuggest ||
        jobRerunRoute.test(pathname) ||
        alternateOutput.test(pathname)
    );
}

export async function serveJobServerBridge(
    request: IncomingMessage, response: ServerResponse, url: URL, context: RequestHandlerContext,
) {
    if (!isLocalDesktopRequest(request)) {
        throw new HttpError(403, "The desktop job bridge is only available on loopback.", "bad_host");
    }
    const method = request.method ?? "";
    if (context.manifest.id !== "wgs-extract" || request.url?.split("?", 1)[0] !== url.pathname || !isAllowed(method, url.pathname)) {
        throw new HttpError(404, "No matching desktop job route.", "not_found");
    }
    if (method !== "POST" && (Number(request.headers["content-length"] ?? 0) !== 0 || request.headers["transfer-encoding"])) {
        throw new HttpError(400, "This route does not accept a request body.", "bad_length");
    }
    const rerun = method === "POST" && jobRerunRoute.test(url.pathname);
    if (rerun && url.search) throw new HttpError(400, "Rerun does not accept query parameters.", "usage");
    if ((url.pathname === workingCopies || workingCopy.test(url.pathname)) && url.search) {
        throw new HttpError(400, "Working copies do not accept query parameters.", "usage");
    }
    if ((url.pathname === jobHistoryRemove || jobHistoryEntry.test(url.pathname)) && url.search) {
        throw new HttpError(400, "Job history removal does not accept query parameters.", "usage");
    }
    if (libraryDeepScan.test(url.pathname) && url.search) {
        throw new HttpError(400, "Folder scans do not accept query parameters.", "usage");
    }
    if (libraryRemovableOutputs.test(url.pathname) && url.search) {
        throw new HttpError(400, "Removable outputs preview does not accept query parameters.", "usage");
    }
    if (alternateOutput.test(url.pathname) && url.search && url.search !== "?check=1" &&
        !/^\?allow_online_only=1(?:&online_only_digest=[a-f0-9]{64})?$/.test(url.search)) {
        throw new HttpError(400, "Alternate output only accepts the preflight or online-only approval.", "usage");
    }

    const photoRoute = libraryPersonPhoto.test(url.pathname);
    const photoUpload = method === "POST" && photoRoute;
    const photoRead = (method === "GET" || method === "HEAD") && photoRoute;
    if (photoUpload && url.search) throw new HttpError(400, "Photo upload does not accept query parameters.", "usage");
    if (method === "DELETE" && photoRoute && url.search) {
        throw new HttpError(400, "Photo removal does not accept query parameters.", "usage");
    }

    const jobServer = context.jobServer;
    if (!jobServer || context.setupContextChanging) throw unavailable();
    const controller = new AbortController();
    const moveController = new AbortController();
    const disconnect = () => controller.abort();
    let unsubscribeWorkspaceMove: (() => void) | undefined;
    let activeEventStream: OpenedForward | undefined;
    const closeForWorkspaceMove = () => {
        activeEventStream?.upstream.destroy();
        moveController.abort();
    };
    response.once("close", disconnect);
    if (response.destroyed) disconnect();
    try {
        let parameters: Record<string, unknown> | undefined;
        let body: string | Buffer | undefined;
        if (photoUpload) {
            body = await readBinaryBody(request, photoMaxBodyBytes);
        } else if (method === "POST") {
            parameters = requestObject(await readJSONBody(request, context.maxBodyBytes, preserveJSONNumber));
            body = JSON.stringify(offlineParameters(url.pathname, parameters));
        }
        if (controller.signal.aborted) return;
        const isEventStream = method === "GET" && eventStream.test(url.pathname);
        const openedEventStream = await withCurrentWorkspace<OpenedForward | undefined>(context, () => {
            const gated = usesJobAdmissionGate(method, url.pathname);
            const run = async (): Promise<OpenedForward | undefined> => {
                if (context.jobServer !== jobServer || context.setupContextChanging) throw unavailable();
                const address = rerun ? jobServer.activeAddress() : await jobServer.address().catch(() => undefined);
                if (controller.signal.aborted) return;
                if (!address || context.jobServer !== jobServer || context.setupContextChanging) throw unavailable();
                const picker = method === "GET" && url.pathname === "/v1/browse" && url.searchParams.has("picker");
                const artifact = method === "GET" && artifactRoute.test(url.pathname);
                const signal = rerun || picker || artifact
                    ? AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)])
                    : controller.signal;
                if (rerun) {
                    await guardedRerun(address, url.pathname, parameters ?? {}, response, signal, async (target) => {
                        if (signal.aborted) return;
                        if (jobServer.activeAddress() !== address || context.setupContextChanging) throw unavailable();
                        await forward(request, response, method, url, target, address, undefined, signal, {
                            clientSignal: controller.signal, upstreamSignal: AbortSignal.timeout(15_000),
                        });
                    });
                } else if (picker) {
                    json(response, await browsePicker(address, url.searchParams, signal));
                } else if (artifact) {
                    const target = await savedArtifact(address, url, signal);
                    await forward(request, response, method, url, target, address, undefined, signal, {
                        clientSignal: controller.signal, upstreamSignal: signal,
                    });
                } else if (photoRead) {
                    await forwardPersonPhoto(request, response, method, `${url.pathname}${url.search}`, address, signal);
                } else if (isEventStream) {
                    // Validate workspace currency and open the upstream stream inside the workspace lease,
                    // registering the move-start listener before releasing the lease so a concurrent
                    // workspace move cannot slip between lease release and stream setup.
                    const opened = await openForward(request, method, url, `${url.pathname}${url.search}`, address, undefined, signal, {
                        clientSignal: controller.signal,
                        upstreamSignal: signal,
                    });
                    if (opened) {
                        activeEventStream = opened;
                        unsubscribeWorkspaceMove = onWorkspaceMoveStart(closeForWorkspaceMove);
                    }
                    return opened;
                } else {
                    const search = url.pathname === "/v1/estimate"
                        ? `?check_dependencies=1${url.searchParams.get("caller_checks") === "1" ? "&caller_checks=1" : ""}`
                        : url.search;
                    await forward(request, response, method, url, `${url.pathname}${search}`, address, body, signal, {
                        clientSignal: controller.signal,
                        upstreamSignal: gated ? undefined : signal,
                        binaryUpload: photoUpload,
                    });
                }
                return undefined;
            };
            return gated
                ? withJobSubmission(jobServer, run, { signal: controller.signal })
                : run();
        }, request);
        if (openedEventStream) {
            await sendOpenedEventStream(openedEventStream, response, moveController.signal);
        }
    } finally {
        unsubscribeWorkspaceMove?.();
        response.removeListener("close", disconnect);
    }
}

function offlineParameters(pathname: string, parameters: Record<string, unknown>) {
    if (operation.test(pathname)) return { ...parameters, network: "off" };
    if (pathname === "/v1/estimate") {
        const params = parameters.params;
        if (typeof params === "object" && params !== null && !Array.isArray(params)) {
            return { ...parameters, params: { ...params, network: "off" } };
        }
    }
    return parameters;
}

async function readBinaryBody(request: IncomingMessage, maxBytes: number): Promise<Buffer> {
    const contentLength = request.headers["content-length"];
    if (typeof contentLength === "string" && /^\d+$/.test(contentLength.trim()) && Number(contentLength) > maxBytes) {
        throw new HttpError(413, "Photo exceeds the 20 MiB size limit.", "too_large");
    }
    const chunks: Buffer[] = [];
    let size = 0;
    for await (const chunk of request) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += buffer.length;
        if (size > maxBytes) {
            throw new HttpError(413, "Photo exceeds the 20 MiB size limit.", "too_large");
        }
        chunks.push(buffer);
    }
    if (size === 0) {
        throw new HttpError(400, "Photo upload cannot be empty.", "usage");
    }
    return Buffer.concat(chunks, size);
}

export interface OpenedPersonPhoto {
    upstream: IncomingMessage;
    status: number;
    headers: Record<string, string>;
    bodyless: boolean;
}

/** Open and validate a person photo response from the local CLI server.
 * ``headerSignal`` bounds waiting for response headers; ``signal`` cancels
 * the upstream connection when the client disconnects. */
export async function openPersonPhoto(
    request: IncomingMessage, method: string, target: string,
    address: JobServerAddress, signal: AbortSignal, headerSignal?: AbortSignal,
): Promise<OpenedPersonPhoto> {
    const headers: Record<string, string> = {};
    for (const name of ["if-none-match", "if-modified-since"]) {
        const value = request.headers[name];
        if (typeof value === "string" && value.length <= 256) headers[name] = value;
    }
    const upstream = await openJobServerResponse(address, method, target, headers, undefined, signal, headerSignal)
        .catch(() => { throw unavailable(502); });
    const status = upstream.statusCode ?? 502;
    const contentType = upstream.headers["content-type"]?.split(";", 1)[0]?.trim().toLowerCase();
    const outHeaders: Record<string, string> = {
        "x-content-type-options": "nosniff",
        "cache-control": "private, no-cache",
    };
    for (const name of ["etag", "last-modified"]) {
        const value = upstream.headers[name];
        if (typeof value === "string") outHeaders[name] = value;
    }
    if (status === 304) {
        return { upstream, status: 304, headers: outHeaders, bodyless: true };
    }
    const contentLength = upstream.headers["content-length"];
    if (typeof contentLength === "string") outHeaders["content-length"] = contentLength;
    const allowedType = status === 200
        ? Boolean(contentType && allowedPhotoMediaTypes.has(contentType))
        : contentType === "application/json";
    if ((status >= 300 && status < 400) || !contentType || !allowedType) {
        upstream.destroy();
        throw unavailable(502);
    }
    outHeaders["content-type"] = contentType;
    if (status !== 200) outHeaders["cache-control"] = "no-store";
    return { upstream, status, headers: outHeaders, bodyless: method === "HEAD" };
}

/** Stream an opened person photo (or 304/HEAD/error) to the client response. */
export async function sendOpenedPersonPhoto(
    photo: OpenedPersonPhoto, response: ServerResponse, signal: AbortSignal,
) {
    try {
        if (photo.bodyless) {
            photo.upstream.destroy();
            response.writeHead(photo.status, photo.headers);
            response.end();
            return;
        }
        response.writeHead(photo.status, photo.headers);
        response.flushHeaders();
        await pipeline(photo.upstream, response, { signal });
    } finally {
        photo.upstream.destroy();
    }
}

/** Stream a guarded person photo (or 304/error) from the local CLI server. */
export async function forwardPersonPhoto(
    request: IncomingMessage, response: ServerResponse, method: string, target: string,
    address: JobServerAddress, signal: AbortSignal, headerSignal?: AbortSignal,
) {
    const photo = await openPersonPhoto(request, method, target, address, signal, headerSignal);
    await sendOpenedPersonPhoto(photo, response, signal);
}

export interface OpenedForward {
    upstream: IncomingMessage;
    status: number;
    contentType: string;
    signal: AbortSignal;
    clientSignal: AbortSignal;
    takeEarlyError?: () => { occurred: boolean; error: unknown };
}

async function openForward(
    request: IncomingMessage, method: string, url: URL, target: string,
    address: JobServerAddress, body: string | Buffer | undefined, signal: AbortSignal,
    delivery: { clientSignal: AbortSignal; upstreamSignal: AbortSignal | undefined; binaryUpload?: boolean },
): Promise<OpenedForward | undefined> {
    const headers: Record<string, string> = {};
    const { clientSignal, upstreamSignal, binaryUpload = false } = delivery;
    if (binaryUpload) {
        const contentType = request.headers["content-type"]?.split(";", 1)[0]?.trim().toLowerCase();
        headers["content-type"] = contentType && (contentType === "application/octet-stream" || allowedPhotoMediaTypes.has(contentType))
            ? contentType
            : "application/octet-stream";
    }
    const id = request.headers["x-wgse-job-id"];
    if (method === "POST" && (operation.test(url.pathname) || alternateOutput.test(url.pathname) || url.pathname === "/v1/estimate") &&
        typeof id === "string") headers["x-wgse-job-id"] = id;
    const origin = request.headers["x-wgse-origin"];
    if (method === "POST" && (operation.test(url.pathname) || url.pathname === "/v1/estimate") && typeof origin === "string") {
        headers["x-wgse-origin"] = origin;
    }
    const lastEventID = request.headers["last-event-id"];
    if (eventStream.test(url.pathname) && typeof lastEventID === "string") headers["last-event-id"] = lastEventID;
    // A gated request without an upstream signal stays open until the CLI answers, even after the
    // renderer disconnects, so an allowed-folder restart cannot stop the CLI before it records the
    // job or finishes the library comparison.
    const upstream = await openJobServerResponse(address, method, target, headers, body, upstreamSignal)
        .catch(() => {
            if (clientSignal.aborted) return undefined;
            throw unavailable(502);
        });
    if (!upstream) return undefined;
    if (clientSignal.aborted) {
        upstream.destroy();
        return undefined;
    }
    if (signal.aborted) {
        upstream.destroy();
        throw unavailable(502);
    }
    const status = upstream.statusCode ?? 502;
    const contentType = upstream.headers["content-type"]?.split(";", 1)[0]?.trim().toLowerCase();
    if ((status >= 300 && status < 400) || !contentType || !responseTypes.has(contentType)) {
        upstream.destroy();
        throw unavailable(502);
    }
    // Pause and capture errors until the caller attaches stream listeners (for
    // example while the event-stream route releases its workspace activity lease).
    let earlyError: unknown;
    let hasEarlyError = false;
    const onEarlyError = (error: unknown) => {
        hasEarlyError = true;
        earlyError = error;
    };
    upstream.pause();
    upstream.on("error", onEarlyError);
    const takeEarlyError = () => {
        upstream.removeListener("error", onEarlyError);
        return { occurred: hasEarlyError, error: earlyError };
    };
    return { upstream, status, contentType, signal, clientSignal, takeEarlyError };
}

export async function sendOpenedEventStream(
    opened: OpenedForward, response: ServerResponse, moveSignal: AbortSignal,
) {
    const noopError = () => {};
    if (opened.clientSignal.aborted || response.destroyed) {
        opened.upstream.on("error", noopError);
        opened.takeEarlyError?.();
        opened.upstream.destroy();
        return;
    }
    if (moveSignal.aborted) {
        opened.upstream.on("error", noopError);
        opened.takeEarlyError?.();
        opened.upstream.destroy();
        if (!response.headersSent) {
            response.writeHead(opened.status, { "content-type": opened.contentType, "cache-control": "no-store" });
        }
        if (!response.writableEnded && !response.destroyed) {
            await new Promise<void>((resolve) => {
                const finish = () => {
                    response.removeListener("close", finish);
                    response.removeListener("error", finish);
                    resolve();
                };
                response.once("close", finish);
                response.once("error", finish);
                response.end(finish);
            });
        }
        return;
    }
    if (opened.signal.aborted) {
        opened.upstream.on("error", noopError);
        opened.takeEarlyError?.();
        opened.upstream.destroy();
        throw unavailable(502);
    }
    const early = opened.takeEarlyError?.();
    if (early?.occurred) {
        opened.upstream.on("error", noopError);
        opened.upstream.destroy();
        throw early.error;
    }
    // Never pass through headers such as Set-Cookie, Location, CORS or credentials.
    response.writeHead(opened.status, { "content-type": opened.contentType, "cache-control": "no-store" });
    response.flushHeaders();
    await new Promise<void>((resolve, reject) => {
        let settled = false;
        let endingGracefully = false;
        const cleanup = () => {
            moveSignal.removeEventListener("abort", onMove);
            opened.clientSignal.removeEventListener("abort", onClientAbort);
            opened.upstream.removeListener("data", onData);
            opened.upstream.removeListener("end", onUpstreamEnd);
            opened.upstream.removeListener("error", onUpstreamError);
            opened.upstream.removeListener("close", onUpstreamClose);
            response.removeListener("drain", onDrain);
            response.removeListener("error", onResponseError);
            response.removeListener("close", onResponseClose);
        };
        const finish = (error?: unknown) => {
            if (settled) return;
            settled = true;
            cleanup();
            if (!opened.upstream.destroyed) {
                opened.upstream.on("error", noopError);
                opened.upstream.destroy();
            }
            if (error) reject(error);
            else resolve();
        };
        const endGracefully = () => {
            if (settled || endingGracefully) return;
            endingGracefully = true;
            opened.upstream.removeListener("data", onData);
            opened.upstream.removeListener("end", onUpstreamEnd);
            opened.upstream.removeListener("error", onUpstreamError);
            opened.upstream.removeListener("close", onUpstreamClose);
            opened.upstream.on("error", noopError);
            opened.upstream.destroy();
            if (!response.writableEnded && !response.destroyed) {
                response.end(() => finish());
            } else {
                finish();
            }
        };
        const onMove = () => {
            endGracefully();
        };
        const onClientAbort = () => {
            opened.upstream.on("error", noopError);
            opened.upstream.destroy();
            finish();
        };
        const onDrain = () => {
            if (!settled && !endingGracefully) opened.upstream.resume();
        };
        const onData = (chunk: Buffer | string) => {
            if (settled || endingGracefully || response.writableEnded || response.destroyed) return;
            if (!response.write(chunk)) {
                opened.upstream.pause();
                response.once("drain", onDrain);
            }
        };
        const onUpstreamEnd = () => {
            if (settled || endingGracefully) return;
            endingGracefully = true;
            if (!response.writableEnded && !response.destroyed) {
                response.end(() => finish());
            } else {
                finish();
            }
        };
        const onUpstreamError = (error: unknown) => {
            if (moveSignal.aborted || endingGracefully) {
                endGracefully();
                return;
            }
            if (opened.clientSignal.aborted) {
                finish();
                return;
            }
            opened.upstream.on("error", noopError);
            opened.upstream.destroy();
            finish(error);
        };
        const onUpstreamClose = () => {
            if (settled || endingGracefully) return;
            if (moveSignal.aborted) {
                endGracefully();
            } else if (opened.clientSignal.aborted) {
                finish();
            } else if (opened.upstream.complete) {
                onUpstreamEnd();
            } else {
                if (!response.writableEnded && !response.destroyed) response.destroy();
                finish();
            }
        };
        const onResponseError = (error: unknown) => {
            opened.upstream.on("error", noopError);
            opened.upstream.destroy();
            finish(opened.clientSignal.aborted ? undefined : error);
        };
        const onResponseClose = () => {
            if (!settled) {
                opened.upstream.on("error", noopError);
                opened.upstream.destroy();
                finish();
            }
        };

        moveSignal.addEventListener("abort", onMove, { once: true });
        opened.clientSignal.addEventListener("abort", onClientAbort, { once: true });
        opened.upstream.on("data", onData);
        opened.upstream.once("end", onUpstreamEnd);
        opened.upstream.once("error", onUpstreamError);
        opened.upstream.once("close", onUpstreamClose);
        response.once("error", onResponseError);
        response.once("close", onResponseClose);

        if (moveSignal.aborted) {
            onMove();
        } else if (opened.clientSignal.aborted || response.destroyed) {
            onClientAbort();
        } else if (
            opened.upstream.readableEnded ||
            (opened.upstream.destroyed && opened.upstream.complete && opened.upstream.readableLength === 0)
        ) {
            onUpstreamEnd();
        } else if (opened.upstream.destroyed) {
            onUpstreamClose();
        } else {
            opened.upstream.resume();
        }
    });
}

async function sendOpenedForward(opened: OpenedForward, response: ServerResponse) {
    const noopError = () => {};
    if (opened.clientSignal.aborted || response.destroyed) {
        opened.upstream.on("error", noopError);
        opened.takeEarlyError?.();
        opened.upstream.destroy();
        return;
    }
    if (opened.signal.aborted) {
        opened.upstream.on("error", noopError);
        opened.takeEarlyError?.();
        opened.upstream.destroy();
        throw unavailable(502);
    }
    const early = opened.takeEarlyError?.();
    if (early?.occurred) {
        opened.upstream.on("error", noopError);
        opened.upstream.destroy();
        throw early.error;
    }
    try {
        // Never pass through headers such as Set-Cookie, Location, CORS or credentials.
        response.writeHead(opened.status, { "content-type": opened.contentType, "cache-control": "no-store" });
        response.flushHeaders();
        await pipeline(opened.upstream, response, { signal: opened.signal });
    } finally {
        opened.upstream.on("error", noopError);
        opened.upstream.destroy();
    }
}

async function forward(
    request: IncomingMessage, response: ServerResponse, method: string, url: URL, target: string,
    address: JobServerAddress, body: string | Buffer | undefined, signal: AbortSignal,
    delivery: { clientSignal: AbortSignal; upstreamSignal: AbortSignal | undefined; binaryUpload?: boolean },
) {
    const opened = await openForward(request, method, url, target, address, body, signal, delivery);
    if (opened) await sendOpenedForward(opened, response);
}

function unavailable(status = 503) {
    return new HttpError(status, "The local WGS Extract job server is unavailable.", "job_server_unavailable");
}

function preserveJSONNumber(_key: string, value: unknown, context?: { source?: string }) {
    // CLI integer parameters can exceed JavaScript's safe integer range.
    if (typeof value !== "number") return value;
    if (context?.source === undefined || !("rawJSON" in JSON) || typeof JSON.rawJSON !== "function") {
        throw new Error("This runtime cannot forward JSON numbers losslessly.");
    }
    return JSON.rawJSON(context.source);
}
