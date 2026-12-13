import { closeSync, openSync, writeSync } from "node:fs";

const trackedTypes = new Set([
  "test:dequeue",
  "test:start",
  "test:complete",
  "test:pass",
  "test:fail",
]);

const eventsPath = new URL(import.meta.url).searchParams.get("events");

export default async function* nodeTestTracker(source) {
  let fd = -1;
  if (eventsPath) {
    try {
      fd = openSync(eventsPath, "a");
    } catch {
      fd = -1;
    }
  }
  try {
    for await (const event of source) {
      if (fd < 0 || !trackedTypes.has(event.type)) {
        continue;
      }
      const line = `${JSON.stringify({
        type: event.type,
        file: event.data?.file ?? null,
        name: event.data?.name ?? null,
        nesting: event.data?.nesting ?? 0,
        line: event.data?.line ?? null,
        ts: Date.now(),
      })}\n`;
      try {
        writeSync(fd, line);
      } catch {
        // Never disrupt test execution if event logging fails.
      }
    }
  } finally {
    if (fd >= 0) {
      try {
        closeSync(fd);
      } catch {
        // Already closed.
      }
    }
  }
}
