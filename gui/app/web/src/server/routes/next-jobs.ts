import type { IncomingMessage, ServerResponse } from "node:http";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { HttpError } from "../errors.js";
import type { JobServer } from "../job-server.js";
import { localJobServerURL } from "../local-job-server-url.js";
import type { RequestHandlerContext } from "./context.js";
import { assertLocalResultRequest, nextResultRoute, serveNextJobResult } from "./next-job-results.js";
import { withCurrentWorkspace } from "./workspace.js";

const snapshotRequests = new WeakMap<JobServer, Promise<void>>();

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

async function forwardResponse(upstream: Response, response: ServerResponse) {
    response.writeHead(upstream.status, {
        "content-type": upstream.headers.get("content-type") ?? "application/json",
        "cache-control": "no-store",
    });
    if (upstream.body) await pipeline(Readable.from(upstream.body), response);
    else response.end();
}

/** The renderer receives job data, never the CLI's bearer or a generic proxy. */
export async function serveNextJobs(
    request: IncomingMessage, response: ServerResponse, url: URL, context: RequestHandlerContext,
) {
    const path = url.pathname.slice("/api/next".length);
    const match = /^\/jobs\/[A-Za-z0-9-]+(?:\/(events|log))?$/.exec(path);
    const method = request.method ?? "";
    const action = match?.[1];
    const result = nextResultRoute(path, method);
    if (context.manifest.id !== "wgs-extract" || !(
        (method === "GET" && (path === "/jobs" || match)) ||
        (method === "DELETE" && match && !action) || result
    )) throw new HttpError(404, "Not found");
    if (result) {
        assertLocalResultRequest(request);
        if (url.search) throw new HttpError(400, "Job result routes do not accept query parameters.");
    }
    if (request.headers["transfer-encoding"] ||
        (request.headers["content-length"] !== undefined && request.headers["content-length"] !== "0")) {
        throw new HttpError(400, "Job requests do not accept a body.");
    }

    const jobServer = context.jobServer;
    if (!jobServer) throw new HttpError(503, "Job server unavailable");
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
            if (action === "log") query.set("tail", "200");
            const headers: Record<string, string> = { authorization: `Bearer ${address.token}` };
            if (result) {
                const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                const read = (suffix: string) => fetch(`${base}${suffix}`, { headers, signal, redirect: "error" });
                const serve = () => serveNextJobResult(result, response, context, read, signal);
                if (address.concurrentJobEvents) await serve();
                else await oneAtATime(jobServer, serve);
                return undefined;
            }
            const after = request.headers["last-event-id"];
            if (action === "events" && typeof after === "string" && /^\d{1,15}$/.test(after)) {
                headers["last-event-id"] = after;
            }
            const send = () => {
                const signal = action === "events" ? controller.signal
                    : AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]);
                return fetch(`${base}${path}?${query}`, { method, headers, signal, redirect: "error" });
            };
            if (!address.concurrentJobEvents) {
                // A server with one socket must finish each snapshot before Stop can use it.
                await oneAtATime(jobServer, async () => forwardResponse(await send(), response));
                return undefined;
            }
            return send();
        }, request);
        if (upstream) await forwardResponse(upstream, response);
    } finally {
        response.off("close", abort);
    }
}
