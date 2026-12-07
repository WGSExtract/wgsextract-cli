import type { IncomingMessage, ServerResponse } from "node:http";
import { pipeline } from "node:stream/promises";
import { HttpError } from "../errors.js";
import { json, readJSONBody } from "../http.js";
import { withJobSubmission } from "../job-admission-gate.js";
import { openJobServerResponse, type JobServerAddress } from "../job-server-client.js";
import { isNumericLoopback } from "../local-job-server-url.js";
import { hasLoopbackRequestHost } from "../request-guard.js";
import { requestObject } from "../request-bodies.js";
import type { RequestHandlerContext } from "./context.js";
import { guardedRerun, jobRerunRoute } from "./job-rerun.js";
import { artifactRoute, browsePicker, savedArtifact } from "./tool-bridge.js";
import { withCurrentWorkspace } from "./workspace.js";

const operation = /^\/v1\/ops\/[a-z0-9-]+(?:\/[a-z0-9-]+)*$/;
const job = /^\/v1\/jobs\/[A-Za-z0-9-]+$/;
const eventStream = /^\/v1\/jobs\/[A-Za-z0-9-]+\/events$/;
const workingCopy = /^\/v1\/working-copies\/[a-f0-9]{64}$/;
const workingCopies = "/v1/working-copies";
const jobHistoryEntry = /^\/v1\/job-history\/[A-Za-z0-9-]+$/;
const jobHistoryRemove = "/v1/job-history/remove";
const alternateOutput = /^\/v1\/jobs\/[A-Za-z0-9-]+\/alternate-output$/;
const libraryPersonEdit = /^\/v1\/library\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})(?:\/remove)?$/;
const libraryVisibility = /^\/v1\/library\/files\/[a-f0-9]{64}\/(?:visibility|origin|person)$/;
const librarySuggest = "/v1/library/suggest";
const reads = new Set([
    "/v1/ops", "/v1/system", "/v1/library", "/v1/disks", "/v1/browse", "/v1/jobs", "/v1/manifest", "/v1/job-history",
    workingCopies,
]);
const posts = new Set([
    "/v1/estimate", "/v1/jobs/analysis-batch", jobHistoryRemove, "/v1/library/register",
    "/v1/library/scan", "/v1/library/import", librarySuggest,
]);
const verifyConversion = "/v1/ops/bam/verify-conversion";
const removeSource = "/v1/ops/bam/remove-source";
const responseTypes = new Set(["application/json", "text/event-stream", "text/plain"]);

function isAllowed(method: string, pathname: string) {
    // Enumerate the conversion follow-ups explicitly. The authenticated CLI
    // still checks the opt-in, confirmation and receipt before any move.
    if (pathname === verifyConversion || pathname === removeSource) return method === "GET" || method === "POST";
    if (method === "GET") return reads.has(pathname) || operation.test(pathname) || job.test(pathname) || artifactRoute.test(pathname)
        || eventStream.test(pathname) || /^\/v1\/jobs\/[A-Za-z0-9-]+\/log$/.test(pathname);
    if (method === "POST") return posts.has(pathname) || operation.test(pathname) || jobRerunRoute.test(pathname)
        || alternateOutput.test(pathname) || libraryPersonEdit.test(pathname) || libraryVisibility.test(pathname);
    return method === "DELETE" && (
        job.test(pathname) || pathname === librarySuggest || workingCopy.test(pathname) || jobHistoryEntry.test(pathname)
    );
}

function isJobSubmission(method: string, pathname: string) {
    return method === "POST" && (
        operation.test(pathname) ||
        pathname === "/v1/jobs/analysis-batch" ||
        jobRerunRoute.test(pathname) ||
        alternateOutput.test(pathname)
    );
}

function isLoopback(address: string | undefined) {
    return address !== undefined && isNumericLoopback(address.replace(/^::ffff:/i, ""));
}

export async function serveJobServerBridge(
    request: IncomingMessage, response: ServerResponse, url: URL, context: RequestHandlerContext,
) {
    if (!hasLoopbackRequestHost(request) || !isLoopback(request.socket.remoteAddress) || !isLoopback(request.socket.localAddress)) {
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
    if (alternateOutput.test(url.pathname) && url.search && url.search !== "?check=1") {
        throw new HttpError(400, "Alternate output only accepts the preflight flag.", "usage");
    }

    const jobServer = context.jobServer;
    if (!jobServer || context.setupContextChanging) throw unavailable();
    const controller = new AbortController();
    const disconnect = () => controller.abort();
    response.once("close", disconnect);
    try {
        const parameters = method === "POST" ? requestObject(await readJSONBody(request, context.maxBodyBytes, preserveJSONNumber)) : undefined;
        const body = parameters && JSON.stringify(offlineParameters(url.pathname, parameters));
        if (controller.signal.aborted) return;
        await withCurrentWorkspace(context, () => {
            const run = async () => {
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
                        await forward(request, response, method, url, target, address, undefined, signal);
                    });
                } else if (picker) {
                    return json(response, await browsePicker(address, url.searchParams, signal));
                } else if (artifact) {
                    const target = await savedArtifact(address, url, signal);
                    await forward(request, response, method, url, target, address, undefined, signal);
                } else {
                    const search = url.pathname === "/v1/estimate"
                        ? `?check_dependencies=1${url.searchParams.get("caller_checks") === "1" ? "&caller_checks=1" : ""}`
                        : url.search;
                    await forward(request, response, method, url, `${url.pathname}${search}`, address, body, signal);
                }
            };
            return isJobSubmission(method, url.pathname)
                ? withJobSubmission(jobServer, run, { signal: controller.signal })
                : run();
        }, request);
    } finally {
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

async function forward(
    request: IncomingMessage, response: ServerResponse, method: string, url: URL, target: string,
    address: JobServerAddress, body: string | undefined, signal: AbortSignal,
) {
    const headers: Record<string, string> = {};
    const id = request.headers["x-wgse-job-id"];
    if (method === "POST" && (operation.test(url.pathname) || alternateOutput.test(url.pathname)) &&
        typeof id === "string") headers["x-wgse-job-id"] = id;
    const origin = request.headers["x-wgse-origin"];
    if (method === "POST" && operation.test(url.pathname) && typeof origin === "string") {
        headers["x-wgse-origin"] = origin;
    }
    const lastEventID = request.headers["last-event-id"];
    if (eventStream.test(url.pathname) && typeof lastEventID === "string") headers["last-event-id"] = lastEventID;
    const upstream = await openJobServerResponse(address, method, target, headers, body, signal)
        .catch(() => { throw unavailable(502); });
    const status = upstream.statusCode ?? 502;
    const contentType = upstream.headers["content-type"]?.split(";", 1)[0]?.trim().toLowerCase();
    if ((status >= 300 && status < 400) || !contentType || !responseTypes.has(contentType)) {
        upstream.destroy();
        throw unavailable(502);
    }
    // Never pass through headers such as Set-Cookie, Location, CORS or credentials.
    response.writeHead(status, { "content-type": contentType, "cache-control": "no-store" });
    response.flushHeaders();
    await pipeline(upstream, response, { signal });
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
