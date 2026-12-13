import { createHmac } from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { defaultPolicy } from "../../../../shared/policy.js";
import { HttpError } from "../errors.js";
import type { JobServer } from "../job-server.js";
import { localJobServerURL } from "../local-job-server-url.js";
import { isLocalDesktopRequest, remoteAccessSuppressedError, requireLocalDesktopRequest } from "../request-guard.js";
import { tokenMatches } from "../token-comparison.js";
import type { RequestHandlerContext } from "./context.js";
import { assertLocalResultRequest, nextResultRoute, serveNextJobResult } from "./next-job-results.js";
import { isRemoteAccessSuppressed } from "./remote-access.js";
import { savedArtifact } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";

const policyLimits = defaultPolicy().limits;
const logPreviewTailLines = String(policyLimits.jobs.log_preview_tail_lines);
const logPreviewMaxBytes = String(policyLimits.jobs.log_preview_max_bytes);
const upstreamHeaderTimeoutMs = policyLimits.http.upstream_response_header_timeout_seconds * 1000;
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

async function forwardResponse(
    upstream: Response,
    response: ServerResponse,
    attachment?: string,
    suppressed = false,
    signal?: AbortSignal,
) {
    if (suppressed) {
        await upstream.body?.cancel().catch(() => undefined);
        throw remoteAccessSuppressedError();
    }
    if (response.destroyed || signal?.aborted) {
        await upstream.body?.cancel().catch(() => undefined);
        return;
    }
    const truncated = upstream.headers.get("x-wgse-log-truncated");
    response.writeHead(upstream.status, {
        "content-type": upstream.headers.get("content-type") ?? "application/json",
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
                query.set("tail", download ? "0" : logPreviewTailLines);
                if (!download && local) {
                    query.set("max_bytes", logPreviewMaxBytes);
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
                const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(upstreamHeaderTimeoutMs)]);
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
                        signal,
                    );
                };
                if (address.concurrentJobEvents) await serve();
                else await oneAtATime(jobServer, serve);
                return undefined;
            }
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
                await oneAtATime(jobServer, async () => forwardResponse(await send(), response, attachment, isSuppressed(), controller.signal));
                return undefined;
            }
            return send();
        }, request);
        if (upstream) await forwardResponse(upstream, response, attachment, isSuppressed(), controller.signal);
    } finally {
        response.off("close", abort);
    }
}
