import { desktopFetch, type ApiPath } from "./desktop-api.ts";

export type EventHandler = (event: string, data: string, id?: string) => void;

export type ServerEventStopReason = "client_error" | "exhausted";

export interface ServerEventOptions {
  baseDelayMs?: number;
  maxDelayMs?: number;
  maxAttempts?: number;
  headerTimeoutMs?: number;
  heartbeatTimeoutMs?: number;
  token?: string | false;
  lastEventId?: string;
  onOpen?: () => void;
  onHealthy?: () => void;
  onStop?: (reason: ServerEventStopReason, status?: number) => void;
}

export interface StreamOnceOptions {
  signal: AbortSignal;
  headerTimeoutMs?: number;
  heartbeatTimeoutMs?: number;
  token?: string | false;
  lastEventId?: string;
  onEventId?: (id: string) => void;
  onOpen?: () => void;
  onHealthy?: () => void;
  onUnauthorized?: () => void;
}

const DEFAULT_BASE_DELAY_MS = 1_000;
const DEFAULT_MAX_DELAY_MS = 30_000;
const DEFAULT_MAX_ATTEMPTS = 8;
const MAX_SSE_BUFFER_CHARS = 256_000;

/**
 * Open a single SSE connection and stream parsed frames until EOF, abort, or timeout.
 * Shared canonical SSE parser used by both global and per-job streams.
 */
export async function streamServerEventsOnce(
  path: ApiPath,
  onEvent: EventHandler,
  options: StreamOnceOptions
): Promise<{ status: number; contentType: string; lastId?: string }> {
  const { signal, headerTimeoutMs, heartbeatTimeoutMs, token, onOpen, onHealthy } = options;
  const streamController = new AbortController();
  const onCallerAbort = () => streamController.abort(signal.reason);
  if (signal.aborted) {
    streamController.abort(signal.reason);
  } else {
    signal.addEventListener("abort", onCallerAbort, { once: true });
  }
  let headerTimer: ReturnType<typeof setTimeout> | undefined;
  let lastId = options.lastEventId;
  try {
    if (headerTimeoutMs && headerTimeoutMs > 0) {
      headerTimer = setTimeout(() => {
        streamController.abort(new Error("Event stream timed out waiting for headers"));
      }, headerTimeoutMs);
    }
    let response: Response;
    try {
      response = await desktopFetch(path, {
        signal: streamController.signal,
        token,
        timeoutMs: null,
        headers: {
          accept: "text/event-stream",
          ...(lastId ? { "last-event-id": lastId } : {}),
        },
      });
    } finally {
      clearTimeout(headerTimer);
      headerTimer = undefined;
    }
    const contentType = response.headers.get("content-type")?.split(";", 1)[0]?.trim() ?? "";
    if (!response.ok) {
      if (response.status === 401) options.onUnauthorized?.();
      await response.body?.cancel();
      return { status: response.status, contentType, lastId };
    }
    if (!response.body) {
      return { status: response.status, contentType, lastId };
    }
    if (contentType && contentType !== "text/event-stream") {
      await response.body.cancel();
      return { status: response.status, contentType, lastId };
    }
    onOpen?.();
    await readEventStream(
      response.body,
      streamController,
      onEvent,
      (id) => {
        lastId = id;
        options.onEventId?.(id);
      },
      () => {
        onHealthy?.();
      },
      heartbeatTimeoutMs
    );
    return { status: response.status, contentType, lastId };
  } finally {
    clearTimeout(headerTimer);
    signal.removeEventListener("abort", onCallerAbort);
  }
}

/** EventSource cannot carry the existing shell token. Keep the resume cursor in a header, never the URL. */
export function watchServerEvents(
  path: ApiPath,
  onEvent: EventHandler,
  onDisconnect: () => void,
  options: ServerEventOptions = {}
) {
  const baseDelayMs = Math.max(0, options.baseDelayMs ?? DEFAULT_BASE_DELAY_MS);
  const maxDelayMs = Math.max(baseDelayMs, options.maxDelayMs ?? DEFAULT_MAX_DELAY_MS);
  const maxAttempts = Math.max(0, options.maxAttempts ?? DEFAULT_MAX_ATTEMPTS);
  const scope = new AbortController();
  const { signal } = scope;
  let cursor = options.lastEventId ?? "";
  let wake: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;

  async function connect() {
    try {
      const result = await streamServerEventsOnce(path, onEvent, {
        signal,
        headerTimeoutMs: options.headerTimeoutMs,
        heartbeatTimeoutMs: options.heartbeatTimeoutMs,
        token: options.token,
        lastEventId: cursor || undefined,
        onEventId: (id) => {
          cursor = id;
        },
        onOpen: options.onOpen,
        onHealthy: () => {
          failures = 0;
          options.onHealthy?.();
        },
      });
      if (result.lastId !== undefined) cursor = result.lastId;
      const isStream = result.contentType === "text/event-stream";
      if (!signal.aborted && (result.status < 200 || result.status >= 300 || !isStream)) {
        if (result.status > 0 && result.status < 500) {
          onDisconnect();
          if (!signal.aborted) options.onStop?.("client_error", result.status);
          return;
        }
      }
    } catch {
      /* Reconcile after disconnect; abort just stops the stream. */
    }
    if (signal.aborted) return;
    onDisconnect();
    if (signal.aborted) return;
    failures += 1;
    if (failures > maxAttempts) {
      options.onStop?.("exhausted");
      return;
    }
    const delay = Math.min(maxDelayMs, baseDelayMs * 2 ** (failures - 1));
    wake = setTimeout(() => {
      if (!signal.aborted) void connect();
    }, delay);
  }

  void connect();
  return () => {
    scope.abort();
    clearTimeout(wake);
  };
}

async function readEventStream(
  body: ReadableStream<Uint8Array>,
  streamController: AbortController,
  onEvent: EventHandler,
  onID: (id: string) => void,
  onHealthy: () => void,
  heartbeatTimeoutMs?: number
): Promise<void> {
  const { signal } = streamController;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  let event = "";
  let id: string | undefined;
  let data: string[] = [];
  let dataChars = 0;
  let heartbeatTimer: ReturnType<typeof setTimeout> | undefined;
  let stalledError: Error | undefined;

  const armHeartbeat = () => {
    clearTimeout(heartbeatTimer);
    if (!heartbeatTimeoutMs || heartbeatTimeoutMs <= 0) return;
    heartbeatTimer = setTimeout(() => {
      stalledError = new Error("Job event stream stalled");
      streamController.abort(stalledError);
      void reader.cancel(stalledError).catch(() => undefined);
    }, heartbeatTimeoutMs);
  };

  try {
    while (!signal.aborted) {
      armHeartbeat();
      const chunk = await reader.read();
      clearTimeout(heartbeatTimer);
      heartbeatTimer = undefined;
      if (stalledError) throw stalledError;
      if (chunk.done) return;
      pending += decoder.decode(chunk.value, { stream: true });
      if (pending.length > MAX_SSE_BUFFER_CHARS) {
        throw new Error("Job event exceeded the stream limit");
      }
      let end: RegExpExecArray | null;
      // A CR at the end of a chunk may be the first half of a CRLF.
      while (!signal.aborted && (end = /\r\n|\n|\r(?!$)/.exec(pending))) {
        const line = pending.slice(0, end.index);
        pending = pending.slice(end.index + end[0].length);
        if (!line) {
          if (id !== undefined) onID(id);
          if (data.length) {
            onHealthy();
            onEvent(event || "message", data.join("\n"), id);
          }
          event = "";
          data = [];
          dataChars = 0;
        } else if (line.startsWith(":")) {
          if (line.slice(1).trim() === "keepalive") {
            onHealthy();
          }
        } else {
          const colon = line.indexOf(":");
          const field = colon < 0 ? line : line.slice(0, colon);
          const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
          if (field === "event") event = value;
          if (field === "data") {
            dataChars += value.length + (data.length ? 1 : 0);
            if (dataChars > MAX_SSE_BUFFER_CHARS) {
              throw new Error("Job event exceeded the stream limit");
            }
            data.push(value);
          }
          if (field === "id" && !value.includes("\0")) id = value;
        }
      }
    }
  } finally {
    clearTimeout(heartbeatTimer);
    heartbeatTimer = undefined;
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
