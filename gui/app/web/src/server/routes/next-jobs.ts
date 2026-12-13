import { createHmac } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import { Readable, Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { HttpError } from "../errors.js";
import type { JobServer } from "../job-server.js";
import { localJobServerURL } from "../local-job-server-url.js";
import {
    sanitizeRemoteArtifactPayload,
    sanitizeRemoteErrorResponse,
    sanitizeRemoteJob,
    sanitizeRemoteJobEvent,
    sanitizeRemoteJobList,
} from "../remote-access.js";
import { isLocalDesktopRequest, remoteAccessSuppressedError, requireLocalDesktopRequest } from "../request-guard.js";
import { tokenMatches } from "../token-comparison.js";
import type { RequestHandlerContext } from "./context.js";
import { assertLocalResultRequest, nextResultRoute, serveNextJobResult } from "./next-job-results.js";
import { isRemoteAccessSuppressed } from "./remote-access.js";
import { savedArtifact } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";

const snapshotRequests = new WeakMap<JobServer, Promise<void>>();
export const nextFullLog = /^\/next-job-log\/([A-Za-z0-9-]+)\/([A-Za-z0-9_-]{43})$/;

function logTicket(id: string, apiToken: string, jobToken: string) {
    return createHmac("sha256", apiToken).update(`next-job-log:${id}:${jobToken}`).digest("base64url");
}

async function oneAtATime(server: JobServer, send: () => Promise<void>) {
    const request = (snapshotRequests.get(server) ?? Promise.resolve()).then(send);
    const settled = request.catch(() => undefined);
    snapshotRequests.set(server, settled);
    try {
        await request;
    } finally {
        if (snapshotRequests.get(server) === settled) snapshotRequests.delete(server);
    }
}

type RemoteSanitizeMode = "job-list" | "job-detail" | "job-events" | "artifact";

const SAFE_SSE_EVENT_PATTERN = /^[A-Za-z0-9_.-]{1,64}$/;
const SAFE_SSE_ID_PATTERN = /^\d{1,15}$/;
const SAFE_SSE_RETRY_PATTERN = /^\d{1,9}$/;

function sanitizeSseLine(line: string): string | null {
    if (line === "") return "";
    if (line.startsWith("data:")) {
        const raw = line.slice("data:".length).trim();
        if (!raw) return "data: {}";
        try {
            return `data: ${JSON.stringify(sanitizeRemoteJobEvent(JSON.parse(raw)))}`;
        } catch {
            return "data: {}";
        }
    }
    if (line.startsWith("event:")) {
        const name = line.slice("event:".length).trim();
        return SAFE_SSE_EVENT_PATTERN.test(name) ? `event: ${name}` : null;
    }
    if (line.startsWith("id:")) {
        const id = line.slice("id:".length).trim();
        return SAFE_SSE_ID_PATTERN.test(id) ? `id: ${id}` : null;
    }
    if (line.startsWith("retry:")) {
        const retry = line.slice("retry:".length).trim();
        return SAFE_SSE_RETRY_PATTERN.test(retry) ? `retry: ${retry}` : null;
    }
    // Drop SSE comments and unknown fields so freeform upstream text cannot leak host paths.
    return null;
}

async function forwardRemoteEvents(
    upstream: Response,
    response: ServerResponse,
    isSuppressed: () => boolean,
    signal?: AbortSignal,
) {
    if (isSuppressed()) {
        await upstream.body?.cancel().catch(() => undefined);
        throw remoteAccessSuppressedError();
    }
    if (response.destroyed || signal?.aborted) {
        await upstream.body?.cancel().catch(() => undefined);
        return;
    }
    response.writeHead(upstream.status, {
        "content-type": "text/event-stream; charset=utf-8",
        "cache-control": "no-store",
    });
    if (!upstream.body) {
        response.end();
        return;
    }
    const decoder = new TextDecoder();
    let buffer = "";
    const sanitize = new Transform({
        transform(chunk, _encoding, callback) {
            if (response.destroyed || isSuppressed()) {
                callback(new Error("remote_sse_closed"));
                return;
            }
            buffer += typeof chunk === "string" ? chunk : decoder.decode(chunk as Uint8Array, { stream: true });
            let newline = buffer.indexOf("\n");
            let out = "";
            while (newline !== -1) {
                const rawLine = buffer.slice(0, newline);
                buffer = buffer.slice(newline + 1);
                const hasCarriage = rawLine.endsWith("\r");
                const line = hasCarriage ? rawLine.slice(0, -1) : rawLine;
                const sanitized = sanitizeSseLine(line);
                if (sanitized !== null) {
                    out += `${sanitized}${hasCarriage ? "\r\n" : "\n"}`;
                }
                newline = buffer.indexOf("\n");
            }
            if (out.length > 0) this.push(out);
            callback();
        },
        flush(callback) {
            buffer += decoder.decode();
            if (buffer.length > 0 && !response.destroyed && !isSuppressed()) {
                const sanitized = sanitizeSseLine(buffer);
                if (sanitized !== null) this.push(sanitized);
            }
            callback();
        },
    });
    const source = Readable.from(upstream.body);
    try {
        await pipeline(source, sanitize, response, ...(signal ? [{ signal }] : []));
    } catch (error) {
        await upstream.body.cancel().catch(() => undefined);
        if (isSuppressed()) {
            if (!response.destroyed) response.destroy();
            return;
        }
        if (response.destroyed) return;
        throw error;
    }
}

async function forwardResponse(
    upstream: Response,
    response: ServerResponse,
    attachment?: string,
    suppressed = false,
    remoteMode?: RemoteSanitizeMode,
    isSuppressed?: () => boolean,
    signal?: AbortSignal,
) {
    if (suppressed || isSuppressed?.()) {
        await upstream.body?.cancel().catch(() => undefined);
        throw remoteAccessSuppressedError();
    }
    if (response.destroyed || signal?.aborted) {
        await upstream.body?.cancel().catch(() => undefined);
        return;
    }
    const rawContentType = upstream.headers.get("content-type");
    const mediaType = ((rawContentType ?? "").split(";", 1)[0] ?? "").trim().toLowerCase();
    if (remoteMode) {
        if (remoteMode === "job-events" && upstream.ok && mediaType === "text/event-stream") {
            await forwardRemoteEvents(upstream, response, isSuppressed ?? (() => suppressed), signal);
            return;
        }
        if (mediaType === "application/json") {
            const text = await upstream.text();
            if (isSuppressed?.() || suppressed) {
                throw remoteAccessSuppressedError();
            }
            if (response.destroyed || signal?.aborted) return;
            let sanitized: unknown;
            try {
                const parsed: unknown = JSON.parse(text);
                if (!upstream.ok) {
                    sanitized = sanitizeRemoteErrorResponse(parsed);
                } else if (remoteMode === "job-list") {
                    sanitized = sanitizeRemoteJobList(parsed);
                } else if (remoteMode === "job-detail") {
                    sanitized = sanitizeRemoteJob(parsed);
                } else if (remoteMode === "artifact") {
                    sanitized = sanitizeRemoteArtifactPayload(parsed);
                } else {
                    sanitized = sanitizeRemoteJobEvent(parsed);
                }
            } catch {
                sanitized = upstream.ok ? {} : { error: { code: "error", message: "Request failed." } };
            }
            const body = JSON.stringify(sanitized);
            response.writeHead(upstream.status, {
                "content-type": "application/json; charset=utf-8",
                "cache-control": "no-store",
                "content-length": String(Buffer.byteLength(body)),
            });
            response.end(body);
            return;
        }
        // Reject unexpected upstream content types in remote mode; never forward raw bodies.
        await upstream.body?.cancel().catch(() => undefined);
        const body = JSON.stringify({
            error: { code: "unexpected_upstream_content_type", message: "Request failed." },
        });
        response.writeHead(502, {
            "content-type": "application/json; charset=utf-8",
            "cache-control": "no-store",
            "content-length": String(Buffer.byteLength(body)),
        });
        response.end(body);
        return;
    }
    const contentType = rawContentType ?? "application/json";
    const truncated = upstream.headers.get("x-wgse-log-truncated");
    response.writeHead(upstream.status, {
        "content-type": contentType,
        "cache-control": "no-store",
        ...(truncated !== null ? { "x-wgse-log-truncated": truncated } : {}),
        ...(attachment && upstream.ok ? { "content-disposition": `attachment; filename="${attachment}"` } : {}),
    });
    if (upstream.body) {
        try {
            await pipeline(Readable.from(upstream.body), response, ...(signal ? [{ signal }] : []));
        } catch (error) {
            await upstream.body.cancel().catch(() => undefined);
            throw error;
        }
    }
    else response.end();
}

/** The renderer receives job data, never the CLI's bearer or a generic proxy. */
export async function serveNextJobs(
    request: IncomingMessage, response: ServerResponse, url: URL, context: RequestHandlerContext,
) {
    const download = nextFullLog.exec(url.pathname);
    const attachment = download ? `${download[1]}.log` : undefined;
    const path = download ? `/jobs/${download[1]}/log` : url.pathname.slice("/api/next".length);
    const match = /^\/jobs\/([A-Za-z0-9-]+)(?:\/(events|log|coverage))?$/.exec(path);
    const method = request.method ?? "";
    const id = match?.[1];
    const action = match?.[2];
    const result = nextResultRoute(path, method);
    const reader = /^\/jobs\/[A-Za-z0-9-]+\/(?:report|variants)$/.test(path) && method === "GET";
    const local = isLocalDesktopRequest(request);
    if (context.manifest.id !== "wgs-extract" || !(
        (method === "GET" && (path === "/jobs" || match)) ||
        (method === "DELETE" && match && !action) || result || reader
    )) throw new HttpError(404, "Not found");
    if (method === "DELETE") requireLocalDesktopRequest(request);
    if (action === "log") assertLocalResultRequest(request, "Job logs are only available on this computer.");
    if (download && url.search) throw new HttpError(400, "Log downloads do not accept query parameters.");
    if (!download && request.url?.split("?", 1)[0] !== url.pathname) throw new HttpError(404, "Not found");
    if (result || action === "coverage") {
        if (!result || result.receipt || !["outputs", "relatedness"].includes(result.action)) assertLocalResultRequest(request);
        if (url.search) throw new HttpError(400, "Job result routes do not accept query parameters.");
    }
    if (request.headers["transfer-encoding"] ||
        (request.headers["content-length"] !== undefined && request.headers["content-length"] !== "0")) {
        throw new HttpError(400, "Job requests do not accept a body.");
    }

    const jobServer = context.jobServer;
    if (!jobServer) throw new HttpError(503, "Job server unavailable");
    const isSuppressed = () => !local && isRemoteAccessSuppressed(context);
    const controller = new AbortController();
    const abort = () => controller.abort();
    response.once("close", abort);
    if (response.destroyed) abort();
    try {
        const upstream = await withCurrentWorkspace(context, async () => {
            if (context.setupContextChanging || context.jobServer !== jobServer) throw new HttpError(503, "Job server unavailable");
            const connect = method === "GET" && !action && url.searchParams.get("connect") === "1";
            const address = connect ? await jobServer.address() : jobServer.activeAddress();
            const base = address && localJobServerURL(address.url);
            if (!address || !base) throw new HttpError(503, "Job server unavailable");
            if (action === "events" && !address.concurrentJobEvents) {
                throw new HttpError(503, "Use job snapshots on this CLI.");
            }

            const query = new URLSearchParams();
            if (path === "/jobs") query.set("detail", "1");
            if (action === "log" && id) {
                const ticket = logTicket(id, context.apiToken, address.token);
                if (download && !tokenMatches(download[2], ticket)) throw new HttpError(404, "Not found");
                query.set("tail", download ? "0" : "200");
                if (!download && local) {
                    query.set("max_bytes", "262144");
                    response.setHeader("x-wgse-full-log", `/next-job-log/${id}/${ticket}`);
                }
            }
            const headers: Record<string, string> = { authorization: `Bearer ${address.token}` };
            if (method === "GET" && !action && !result && local) {
                headers["x-wgse-job-inputs"] = "1";
            }
            if (method === "GET" && id && !action && local) {
                headers["x-wgse-job-invocation"] = "1";
            }
            if (result) {
                const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                const read = (suffix: string) => fetch(`${base}${suffix}`, { headers, signal, redirect: "error" });
                const serve = () => serveNextJobResult(result, response, context, read, signal, local);
                if (address.concurrentJobEvents) await serve();
                else await oneAtATime(jobServer, serve);
                return undefined;
            }
            if (reader) {
                const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                const serve = async () => {
                    const target = await savedArtifact(address, new URL(`/v1${path}${url.search}`, base), signal);
                    await forwardResponse(
                        await fetch(`${base.replace(/\/v1$/, "")}${target}`, { headers, signal, redirect: "error" }),
                        response,
                        undefined,
                        isSuppressed(),
                        local ? undefined : "artifact",
                        isSuppressed,
                        signal,
                    );
                };
                if (address.concurrentJobEvents) await serve();
                else await oneAtATime(jobServer, serve);
                return undefined;
            }
            const remoteMode: RemoteSanitizeMode | undefined = local
                ? undefined
                : path === "/jobs"
                    ? "job-list"
                    : action === "events"
                        ? "job-events"
                        : "job-detail";
            const after = request.headers["last-event-id"];
            if (action === "events" && typeof after === "string" && /^\d{1,15}$/.test(after)) {
                headers["last-event-id"] = after;
            }
            const send = () => {
                const signal = action === "events" || download ? controller.signal
                    : AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                return fetch(`${base}${path}?${query}`, { method, headers, signal, redirect: "error" });
            };
            if (!address.concurrentJobEvents) {
                // A server with one socket must finish each snapshot before Stop can use it.
                await oneAtATime(jobServer, async () => forwardResponse(
                    await send(), response, attachment, isSuppressed(), remoteMode, isSuppressed, controller.signal,
                ));
                return undefined;
            }
            return { response: await send(), remoteMode };
        }, request);
        if (upstream) {
            await forwardResponse(
                upstream.response, response, attachment, isSuppressed(), upstream.remoteMode, isSuppressed, controller.signal,
            );
        }
    } finally {
        response.off("close", abort);
    }
}
