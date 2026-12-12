import { Agent, request as httpRequest, type IncomingMessage } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import type { LooseRecord } from "../../../shared/types.js";
import type { Job as TransportJob } from "../../../shared/generated/server-transport.js";
import { errorMessage, HttpError } from "./errors.js";
import { localJobServerURL } from "./local-job-server-url.js";

/** Where a running job server listens, as it announced on stdout. */
export interface JobServerAddress {
    url: string;
    token: string;
    clientJobIDs?: boolean;
    referenceRemoval?: boolean;
    destructiveAllowed?: boolean;
    offlineJobRerun?: boolean;
    guardedJobRerun?: boolean;
    guardedPublicDownload?: boolean;
    concurrentJobEvents?: boolean;
}

/** A job record; servers may add fields. `exit_code` is set once the job has finished. */
export interface JobRecord extends LooseRecord, Pick<TransportJob, "id"> {
    // This tolerant reader accepts future statuses and unvalidated errors.
    status: string;
    exit_code?: TransportJob["exit_code"] | null;
    error?: unknown;
}

export interface JobEvent {
    type: string;
    data: LooseRecord;
}

export async function publicDownload(
    address: JobServerAddress, parameters: LooseRecord, id?: string, origin?: string,
): Promise<LooseRecord> {
    const response = await openJobServerResponse(address, "POST", "/v1/downloads", {
        "content-type": "application/json",
        ...(id ? { "X-WGSE-Job-ID": id } : {}),
        ...(id && origin ? { "X-WGSE-Origin": origin } : {}),
    }, JSON.stringify(parameters), AbortSignal.timeout(submissionTimeoutMs));
    try {
        const chunks: Buffer[] = [];
        let length = 0;
        for await (const chunk of response) {
            if (!Buffer.isBuffer(chunk) || (length += chunk.length) > 256_000) {
                throw new HttpError(502, "The CLI download review response is too large.");
            }
            chunks.push(chunk);
        }
        const value: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        if (!value || typeof value !== "object" || Array.isArray(value)) {
            throw new HttpError(502, "The CLI did not report a download review.");
        }
        const body = value as LooseRecord;
        const status = response.statusCode ?? 502;
        if (status !== (id ? 202 : 200)) {
            throw new HttpError(status >= 400 && status < 600 ? status : 502, describeError(body), responseErrorCode(body));
        }
        return body;
    } finally {
        response.destroy();
    }
}

export type StartJobResult =
    | { kind: "accepted"; job: JobRecord }
    | { kind: "blocked"; reason: string }
    | { kind: "rejected" | "unavailable" | "indeterminate"; reason: string };

const submissionTimeoutMs = 15_000;
const jobPollIntervalMs = 500;
const transientConnectionCodes = new Set(["ECONNREFUSED", "ECONNRESET", "EPIPE", "UND_ERR_SOCKET"]);
const terminalJobStatuses = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
const bridgeIdleTimeoutMs = 4_000;
// Explicit bounded keep-alive agent for short-lived ordinary requests (status,
// cancellation, submissions, library): keep all 16 sockets reserved apart from
// long-lived SSE/wait requests, matching the CLI's 16/16 connection split, and
// close idle sockets before its 10 s header timeout.
const bridgeAgent = new Agent({
    keepAlive: true,
    keepAliveMsecs: 1_000,
    maxSockets: 16,
    maxFreeSockets: 2,
    timeout: bridgeIdleTimeoutMs,
});
// Reset per-request idle timeouts and unref free pooled sockets so idle
// keep-alive connections never hold a test or shutdown process open.
bridgeAgent.on("free", (socket) => {
    socket.setTimeout(bridgeIdleTimeoutMs);
    socket.unref();
});
// Separate bounded pool for long-lived event streams and wait-slot requests so
// up to 16 concurrent streams can never starve ordinary cancellation/status calls.
const streamBridgeAgent = new Agent({
    keepAlive: false,
    maxSockets: 16,
});

const bridgeEventStreamPath = /^\/v1\/jobs\/[^/]+\/events$/;

function isLongLivedBridgeRequest(method: string, path: string): boolean {
    let parsed: URL;
    try {
        parsed = new URL(path, "http://127.0.0.1");
    } catch {
        return false;
    }
    if (method === "GET" && bridgeEventStreamPath.test(parsed.pathname)) {
        return true;
    }
    if (method === "POST" && parsed.pathname === "/v1/library/suggest-person") {
        return true;
    }
    const wait = parsed.searchParams.get("wait");
    return wait !== null && wait !== "" && wait !== "0";
}

/** Close all pooled bridge sockets on shutdown or job-server stop. */
export function destroyBridgeAgent(): void {
    bridgeAgent.destroy();
    streamBridgeAgent.destroy();
}

/** Starts a job once. A lost reply can be recovered by reading the original ID, not by submitting again. */
export async function startJob(address: JobServerAddress, id: string | null, operation: string, parameters: LooseRecord, card = false): Promise<StartJobResult> {
    if (!localJobServerURL(address.url)) {
        return { kind: "rejected", reason: "Local job server requires a numeric loopback URL." };
    }
    let reason: string;
    try {
        const response = await request(address, "POST", `/ops/${operation}${card ? "?card=1" : ""}`,
            parameters, AbortSignal.timeout(submissionTimeoutMs), id ? { "X-WGSE-Job-ID": id } : undefined);
        const body = await response.json().catch(() => undefined) as LooseRecord | undefined;
        if (response.ok && isJobRecord(body) && (id === null || body.id === id)) {
            return { kind: "accepted", job: body };
        }
        reason = `HTTP ${response.status}: ${describeError(body)}`;
        const code = responseErrorCode(body);
        if (response.status === 409 && code === "in_use") return { kind: "blocked", reason };
        if (code && rejectionStatus.get(code) === response.status) {
            return { kind: "rejected", reason };
        }
        if (response.status === 409 && code === "job_id_in_use") {
            return { kind: "indeterminate", reason };
        }
    }
    catch (error) {
        reason = errorMessage(error);
        if (error instanceof Error && error.cause instanceof Error
            && "code" in error.cause && error.cause.code === "ECONNREFUSED") {
            return { kind: "unavailable", reason };
        }
    }
    const job = id ? await getJob(address, id, AbortSignal.timeout(submissionTimeoutMs)).catch(() => undefined) : undefined;
    return job ? { kind: "accepted", job } : { kind: "indeterminate", reason };
}

// Only the job server's explicit pre-acceptance errors allow direct fallback.
const rejectionStatus = new Map([
    ["bad_length", 400], ["bad_json", 400], ["bad_headers", 400], ["usage", 400], ["invalid_job_id", 400],
    ["unauthorized", 401], ["bad_host", 403], ["bad_origin", 403], ["path_not_allowed", 403],
    ["destructive", 403], ["unknown_op", 404], ["not_found", 404], ["too_large", 413],
    ["stopping", 503],
]);

function responseErrorCode(body: LooseRecord | undefined): string | undefined {
    const error = body?.error;
    if (error && typeof error === "object" && "code" in error && typeof error.code === "string") {
        return error.code;
    }
    return undefined;
}

/** Follows the job to completion. Busy event streams fall back to short status requests. */
export async function followJob(address: JobServerAddress, id: string, onEvent: (event: JobEvent) => void, signal?: AbortSignal): Promise<void> {
    const response = await retryJobRequest(() =>
        request(address, "GET", `/jobs/${encodeURIComponent(id)}/events`, undefined, signal), signal);
    if (response.status === 503) {
        const body = await response.json().catch(() => undefined) as LooseRecord | undefined;
        if (responseErrorCode(body) === "busy") {
            return pollJob(address, id, onEvent, signal);
        }
    }
    if (!response.ok || !response.body) {
        throw new Error(`Job events for ${id}: HTTP ${response.status}`);
    }
    let buffer = "";
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
        buffer = (buffer + chunk).replaceAll("\r\n", "\n");
        let end: number;
        while ((end = buffer.indexOf("\n\n")) >= 0) {
            const event = parseEvent(buffer.slice(0, end));
            buffer = buffer.slice(end + 2);
            if (event) {
                onEvent(event);
            }
        }
    }
}

async function pollJob(address: JobServerAddress, id: string, onEvent: (event: JobEvent) => void, signal?: AbortSignal): Promise<void> {
    let lastStatus: string | undefined;
    let lastProgress: string | undefined;
    while (true) {
        const job = await getJob(address, id, signal);
        if (job.status !== lastStatus) {
            lastStatus = job.status;
            onEvent({ type: "status", data: { status: job.status } });
        }
        const progress = job.progress;
        if (progress && typeof progress === "object" && !Array.isArray(progress)) {
            const key = JSON.stringify(progress);
            if (key !== lastProgress) {
                lastProgress = key;
                onEvent({ type: "progress", data: progress as LooseRecord });
            }
        }
        if (typeof job.finished === "string" || typeof job.exit_code === "number"
            || ["succeeded", "failed", "cancelled", "interrupted"].includes(job.status)) {
            return;
        }
        await pauseJobRequest(jobPollIntervalMs, signal);
    }
}

async function retryJobRequest<T>(send: () => Promise<T>, signal?: AbortSignal): Promise<T> {
    for (let attempt = 0; ; attempt += 1) {
        try {
            return await send();
        }
        catch (error) {
            const cause = error instanceof TypeError ? error.cause : undefined;
            const code = cause instanceof Error && "code" in cause ? cause.code : undefined;
            // At its connection limit the server may close a socket without an HTTP response.
            if (signal?.aborted || attempt >= 3 || typeof code !== "string" || !transientConnectionCodes.has(code)) {
                throw error;
            }
            await pauseJobRequest(jobPollIntervalMs * 2 ** attempt, signal);
        }
    }
}

function pauseJobRequest(ms: number, signal?: AbortSignal) {
    return delay(ms, undefined, signal ? { signal } : undefined);
}

export async function cancelJob(address: JobServerAddress, id: string, signal?: AbortSignal): Promise<void> {
    const response = await retryJobRequest(() => request(address, "DELETE", `/jobs/${encodeURIComponent(id)}`, undefined, signal), signal);
    // 409: it had already finished.
    if (!response.ok && response.status !== 409) {
        throw new Error(`Cancelling job ${id}: HTTP ${response.status}`);
    }
}

export async function getJob(address: JobServerAddress, id: string, signal?: AbortSignal): Promise<JobRecord> {
    const response = await retryJobRequest(() =>
        request(address, "GET", `/jobs/${encodeURIComponent(id)}`, undefined, signal), signal);
    const body = await response.json().catch(() => undefined) as LooseRecord | undefined;
    if (!response.ok || !isJobRecord(body) || body.id !== id) {
        throw new Error(`Job ${id}: HTTP ${response.status}: ${describeError(body)}`);
    }
    return body;
}

/** The job's whole log, or "" when the server has none. */
export async function jobLog(address: JobServerAddress, id: string, signal?: AbortSignal): Promise<string> {
    const response = await retryJobRequest(() =>
        request(address, "GET", `/jobs/${encodeURIComponent(id)}/log?tail=0`, undefined, signal), signal);
    return response.ok ? response.text() : "";
}

/** The running local CLI server's version from its loopback health endpoint, or undefined when unavailable. */
export async function jobServerVersion(address: JobServerAddress, signal?: AbortSignal): Promise<string | undefined> {
    const response = await request(address, "GET", "/health", undefined, signal);
    if (!response.ok) return undefined;
    const body = await response.json().catch(() => undefined) as LooseRecord | undefined;
    const version = typeof body?.version === "string" ? body.version.trim() : "";
    return version || undefined;
}

/** True when any listed job is not in a terminal status. Throws if job state cannot be read. */
export async function hasActiveJobs(address: JobServerAddress, signal?: AbortSignal): Promise<boolean> {
    const response = await request(address, "GET", "/jobs", undefined, signal);
    if (!response.ok) {
        throw new Error(`Listing jobs: HTTP ${response.status}`);
    }
    const body = await response.json() as unknown;
    if (!body || typeof body !== "object" || !("jobs" in body) || !Array.isArray(body.jobs)) {
        throw new Error("Invalid jobs listing response.");
    }
    return body.jobs.some((job: unknown) => {
        if (!job || typeof job !== "object" || !("status" in job) || typeof job.status !== "string") return true;
        return !terminalJobStatuses.has(job.status);
    });
}

function request(address: JobServerAddress, method: string, path: string, body?: LooseRecord, signal?: AbortSignal, headers?: Record<string, string>): Promise<Response> {
    const local = localJobServerURL(address.url);
    if (!local) return Promise.reject(new Error("Local job server requires a numeric loopback URL."));
    return fetch(`${local}${path}`, {
        method,
        redirect: "error",
        headers: {
            ...jobServerAuthorization(address),
            ...(body ? { "content-type": "application/json" } : {}),
            ...headers,
        },
        ...(body ? { body: JSON.stringify(body) } : {}),
        ...(signal ? { signal } : {}),
    });
}

function jobServerAuthorization(address: JobServerAddress) {
    return { authorization: `Bearer ${address.token}` };
}

/** Open a raw HTTP response for the desktop bridge, without redirects or any browser credentials.
 * If ``headerSignal`` is supplied, it aborts the request only until response headers arrive;
 * ``signal`` governs the full request and body stream lifetime; omit it to keep a
 * submission open until the CLI answers even after the renderer disconnects. */
export async function openJobServerResponse(
    address: JobServerAddress, method: string, path: string, headers: Record<string, string>,
    body: string | Buffer | undefined, signal?: AbortSignal,
    headerSignal?: AbortSignal,
): Promise<IncomingMessage> {
    const local = localJobServerURL(address.url);
    if (!local) throw new Error("Local job server requires a numeric loopback URL.");
    const base = new URL(local);
    if (base.protocol !== "http:" || base.pathname !== "/v1") {
        throw new Error("Invalid local HTTP job-server address.");
    }
    const bodyHeaders: Record<string, string | number> = body === undefined
        ? {}
        : {
            ...("content-type" in headers ? {} : { "content-type": "application/json" }),
            "content-length": Buffer.byteLength(body),
        };
    return new Promise((resolve, reject) => {
        if (headerSignal?.aborted) {
            reject(headerSignal.reason instanceof Error
                ? headerSignal.reason
                : new Error("Local job server response header timed out."));
            return;
        }
        const onHeaderAbort = () => {
            upstream.destroy(headerSignal?.reason instanceof Error
                ? headerSignal.reason
                : new Error("Local job server response header timed out."));
        };
        const cleanup = () => headerSignal?.removeEventListener("abort", onHeaderAbort);
        const agent = isLongLivedBridgeRequest(method, path) ? streamBridgeAgent : bridgeAgent;
        const upstream = httpRequest(base, {
            agent, method, path, ...(signal ? { signal } : {}),
            headers: {
                ...headers,
                ...jobServerAuthorization(address),
                ...bodyHeaders,
            },
        }, (response) => {
            cleanup();
            resolve(response);
        });
        headerSignal?.addEventListener("abort", onHeaderAbort, { once: true });
        upstream.once("close", cleanup);
        upstream.once("error", (error) => {
            cleanup();
            reject(error);
        });
        // The CLI's longest wait is 600 seconds. This is an idle limit, not a stream duration limit.
        upstream.setTimeout(610_000, () => upstream.destroy(new Error("Local job server timed out.")));
        upstream.end(body);
    });
}

function parseEvent(block: string): JobEvent | undefined {
    let type = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
        if (line.startsWith("event:")) {
            type = line.slice(6).trim();
        }
        else if (line.startsWith("data:")) {
            data.push(line.slice(5).trimStart());
        }
    }
    if (data.length === 0) {
        return undefined;
    }
    try {
        const parsed: unknown = JSON.parse(data.join("\n"));
        return parsed && typeof parsed === "object" ? { type, data: parsed as LooseRecord } : undefined;
    }
    catch {
        return undefined;
    }
}

function isJobRecord(value: LooseRecord | undefined): value is JobRecord {
    return typeof value?.id === "string" && value.id.trim() !== "" && value.id !== "." && value.id !== ".."
        && typeof value.status === "string" && value.status.trim() !== "";
}

function describeError(body: LooseRecord | undefined): string {
    const error = body?.error;
    if (error && typeof error === "object" && "message" in error) {
        return String(error.message);
    }
    return "no job in the response";
}
