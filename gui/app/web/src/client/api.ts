import { reserveStream } from "./stream-slots.js";

type ApiOptions = {
    method?: string;
    body?: unknown;
    signal?: AbortSignal;
    keepalive?: boolean;
    /** Explicit bundle generation header override; `null` omits the header. */
    bundleGeneration?: number | null;
};

type TokenGlobal = typeof globalThis & { __GFC_API_TOKEN__?: unknown };

export const STALE_BUNDLE_GENERATION_STATUS = 412;
export const STALE_BUNDLE_GENERATION_CODE = "stale_bundle_generation";

export class ApiResponseError extends Error {
    constructor(message: string, readonly body: unknown, readonly status?: number) {
        super(message);
    }
}

export function isStaleBundleGenerationError(error: unknown): error is ApiResponseError {
    if (!(error instanceof ApiResponseError)) {
        return false;
    }
    if (error.status === STALE_BUNDLE_GENERATION_STATUS) {
        return true;
    }
    return Boolean(
        error.body &&
        typeof error.body === "object" &&
        "code" in error.body &&
        error.body.code === STALE_BUNDLE_GENERATION_CODE,
    );
}

type BundleResponseErrorReporter = (error: ApiResponseError, bundleGeneration: number | null | undefined) => void;
type BundleRequestTracker = () => BundleResponseErrorReporter;

let cachedToken: string | undefined;
let workspaceMoveRevision: string | undefined;
let bundleRequestTracker: BundleRequestTracker | undefined;

export function registerBundleRequestTracker(tracker: BundleRequestTracker) {
    bundleRequestTracker = tracker;
}

export function setWorkspaceMoveRevision(revision: string | undefined) {
    workspaceMoveRevision = revision;
}

/** The per-launch API token: injected by the desktop shell, or embedded in index.html for the plain web server. */
function apiToken(): string {
    if (cachedToken === undefined) {
        const injected = (globalThis as TokenGlobal).__GFC_API_TOKEN__;
        cachedToken = typeof injected === "string"
            ? injected
            : globalThis.document?.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
    }
    return cachedToken;
}

function requestInit(options: ApiOptions): RequestInit {
    const headers: Record<string, string> = { "x-gfc-token": apiToken() };
    if (workspaceMoveRevision !== undefined) headers["x-wgse-workspace-revision"] = workspaceMoveRevision;
    if (options.bundleGeneration !== undefined && options.bundleGeneration !== null) {
        headers["x-wgse-bundle-generation"] = String(options.bundleGeneration);
    }
    const method = options.method ?? (options.body === undefined ? "GET" : "POST");
    if (method !== "GET") {
        headers["content-type"] = "application/json";
    }
    return {
        method,
        cache: "no-store",
        headers,
        ...(options.keepalive ? { keepalive: true } : {}),
        ...(method !== "GET" ? { body: JSON.stringify(options.body ?? {}) } : {}),
        ...(options.signal ? { signal: options.signal } : {}),
    };
}

export async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
    const reportResponseError = bundleRequestTracker?.();
    const response = await fetch(path, requestInit(options));
    const text = await response.text();
    let body: unknown = null;
    if (text.trim()) {
        try {
            body = JSON.parse(text);
        }
        catch (_error) {
            if (!response.ok) {
                const error = new ApiResponseError(response.statusText || `HTTP ${response.status}`, text, response.status);
                reportResponseError?.(error, options.bundleGeneration);
                throw error;
            }
            throw new Error(`Expected JSON response from ${path}.`);
        }
    }
    if (!response.ok) {
        const error = new ApiResponseError(responseError(body, response), body, response.status);
        reportResponseError?.(error, options.bundleGeneration);
        throw error;
    }
    return (body ?? {}) as T;
}

/**
 * POSTs to an NDJSON streaming endpoint and calls `onEvent` for each event. Throws if the stream ends
 * without a `complete` event; aborting `signal` cancels the server-side run.
 */
export async function apiStream<Event extends { type?: unknown }>(
    path: string,
    body: unknown,
    onEvent: (event: Event) => void,
    { signal, label, onRequest, useReservedConnection, bundleGeneration }: {
        signal?: AbortSignal; label: string; onRequest?: () => void; useReservedConnection?: boolean; bundleGeneration?: number | null;
    },
): Promise<void> {
    const slot = useReservedConnection ? undefined : reserveStream(signal);
    const release = typeof slot === "function" ? slot : slot && await slot;
    try {
        signal?.throwIfAborted();
        onRequest?.();
        await readStream(path, body, onEvent, signal, label, bundleGeneration);
    }
    finally {
        release?.();
    }
}

async function readStream<Event extends { type?: unknown }>(
    path: string,
    body: unknown,
    onEvent: (event: Event) => void,
    signal: AbortSignal | undefined,
    label: string,
    bundleGeneration?: number | null,
) {
    const reportResponseError = bundleRequestTracker?.();
    const response = await fetch(
        path,
        requestInit({
            method: "POST",
            body,
            ...(signal ? { signal } : {}),
            ...(bundleGeneration !== undefined ? { bundleGeneration } : {}),
        }),
    );
    if (!response.ok) {
        const text = await response.text();
        let parsed: unknown = null;
        try {
            parsed = text.trim() ? JSON.parse(text) : null;
        }
        catch {
            parsed = text;
        }
        const error = new ApiResponseError(responseError(parsed, response), parsed, response.status);
        reportResponseError?.(error, bundleGeneration);
        throw error;
    }
    if (!response.body) {
        throw new Error(`${label} did not include a response body.`);
    }
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    let sawComplete = false;
    const handleLine = (line: string) => {
        if (!line.trim()) {
            return;
        }
        let event: Event;
        try {
            event = JSON.parse(line);
        }
        catch {
            throw new Error(`${label} returned invalid JSON event: ${line.trim().slice(0, 160)}`);
        }
        sawComplete ||= event?.type === "complete";
        onEvent(event);
    };
    try {
        while (true) {
            const { value, done } = await reader.read();
            if (done) {
                break;
            }
            buffer += value;
            const lines = buffer.split(/\r?\n/);
            buffer = lines.pop() ?? "";
            lines.forEach(handleLine);
        }
        handleLine(buffer);
        if (!sawComplete) {
            throw new Error(`${label} ended before completion.`);
        }
    }
    finally {
        await reader.cancel().catch(() => undefined);
        reader.releaseLock();
    }
}

function responseError(body: unknown, response: Response): string {
    if (body && typeof body === "object" && "error" in body) {
        return String(body.error);
    }
    if (typeof body === "string" && body.trim()) {
        return body;
    }
    return response.statusText || `HTTP ${response.status}`;
}
