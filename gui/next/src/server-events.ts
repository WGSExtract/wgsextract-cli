import { desktopFetch } from "./desktop-api.ts";

type EventHandler = (event: string, data: string) => void;

/** EventSource cannot carry the existing shell token. Keep the resume cursor in a header, never the URL. */
export function watchServerEvents(path: `/v1/${string}`, onEvent: EventHandler, onDisconnect: () => void) {
  const scope = new AbortController();
  const { signal } = scope;
  let cursor = "";
  let wake: ReturnType<typeof setTimeout>;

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
          if (!signal.aborted) onDisconnect();
          return;
        }
      } else {
        await readEvents(response.body, signal, onEvent, (id) => {
          cursor = id;
        });
      }
    } catch {
      /* Reconcile after disconnect; abort just stops the stream. */
    }
    if (!signal.aborted) {
      onDisconnect();
      wake = setTimeout(() => {
        void connect();
      }, 1_000);
    }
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
  onID: (id: string) => void
) {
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
          if (data.length) onEvent(event || "message", data.join("\n"));
          event = "";
          data = [];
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
