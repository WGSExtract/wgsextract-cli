import { desktopFetch } from "./desktop-api.ts";

type EventHandler = (event: string, data: string) => void;

export type ServerEventStopReason = "client_error" | "exhausted";

export interface ServerEventOptions {
  baseDelayMs?: number;
  maxDelayMs?: number;
  maxAttempts?: number;
  onStop?: (reason: ServerEventStopReason) => void;
}

const DEFAULT_BASE_DELAY_MS = 1_000;
const DEFAULT_MAX_DELAY_MS = 30_000;
const DEFAULT_MAX_ATTEMPTS = 8;

/** EventSource cannot carry the existing shell token. Keep the resume cursor in a header, never the URL. */
export function watchServerEvents(
  path: `/v1/${string}`,
  onEvent: EventHandler,
  onDisconnect: () => void,
  options: ServerEventOptions = {}
) {
  const baseDelayMs = Math.max(0, options.baseDelayMs ?? DEFAULT_BASE_DELAY_MS);
  const maxDelayMs = Math.max(baseDelayMs, options.maxDelayMs ?? DEFAULT_MAX_DELAY_MS);
  const maxAttempts = Math.max(0, options.maxAttempts ?? DEFAULT_MAX_ATTEMPTS);
  const scope = new AbortController();
  const { signal } = scope;
  let cursor = "";
  let wake: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;

  async function connect() {
    try {
      const response = await desktopFetch(path, {
        signal,
        headers: { accept: "text/event-stream", ...(cursor ? { "last-event-id": cursor } : {}) },
      });
      if (
        !response.ok ||
        response.headers.get("content-type")?.split(";", 1)[0] !== "text/event-stream" ||
        !response.body
      ) {
        await response.body?.cancel();
        if (response.status < 500) {
          if (!signal.aborted) {
            onDisconnect();
            if (!signal.aborted) options.onStop?.("client_error");
          }
          return;
        }
      } else {
        await readEvents(
          response.body,
          signal,
          onEvent,
          (id) => {
            cursor = id;
          },
          () => {
            failures = 0;
          }
        );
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

async function readEvents(
  body: ReadableStream<Uint8Array>,
  signal: AbortSignal,
  onEvent: EventHandler,
  onID: (id: string) => void,
  onHealthy: () => void
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  let event = "";
  let id: string | undefined;
  let data: string[] = [];
  try {
    while (!signal.aborted) {
      const chunk = await reader.read();
      if (chunk.done) return;
      pending += decoder.decode(chunk.value, { stream: true });
      let end: RegExpExecArray | null;
      // A CR at the end of a chunk may be the first half of a CRLF.
      while (!signal.aborted && (end = /\r\n|\n|\r(?!$)/.exec(pending))) {
        const line = pending.slice(0, end.index);
        pending = pending.slice(end.index + end[0].length);
        if (!line) {
          if (id !== undefined) onID(id);
          if (data.length) {
            onHealthy();
            onEvent(event || "message", data.join("\n"));
          }
          event = "";
          data = [];
        } else if (line.startsWith(":")) {
          if (line.slice(1).trim() === "keepalive") {
            onHealthy();
          }
        } else {
          const colon = line.indexOf(":");
          const field = colon < 0 ? line : line.slice(0, colon);
          const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
          if (field === "event") event = value;
          if (field === "data") data.push(value);
          if (field === "id" && !value.includes("\0")) id = value;
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
