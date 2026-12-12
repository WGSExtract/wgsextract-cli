import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { fileURLToPath } from "node:url";
import { preparePreviewCache } from "./vite-cache.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const live = new Set();
const previewsByOrigin = new Map();
const DEFAULT_START_RETRIES = 5;

// Stop the preview and everything it started, even if its test hangs or times out (#2011).
function stop(child, signal = "SIGTERM") {
  if (child.exitCode !== null || child.signalCode !== null) return;
  try {
    if (process.platform === "win32")
      spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
    else process.kill(-child.pid, signal);
  } catch {
    // Already gone.
  }
}

function stopLivePreviewsOnExit() {
  for (const child of live) stop(child, "SIGKILL");
}

// Prepend so child dev.mjs processes are killed before vite-cache.mjs removes run dirs on exit.
process.prependListener("exit", stopLivePreviewsOnExit);

function isPortInUseError(text) {
  return /EADDRINUSE|Port \d+ is already in use|is already in use/i.test(text);
}

function hasCacheDirArg(args) {
  return args.some((arg) => arg === "--cache-dir" || arg.startsWith("--cache-dir="));
}

function hasFixedPortArg(args) {
  return args.some(
    (arg, index) => (arg === "--port" && args[index + 1] !== "0") || (arg.startsWith("--port=") && arg !== "--port=0")
  );
}

async function waitForLogsFlush(closed) {
  let timer;
  try {
    await Promise.race([
      closed,
      new Promise((resolve) => {
        timer = setTimeout(resolve, 500);
        timer.unref?.();
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export class PreviewSetupError extends Error {
  constructor(message, { portInUse = false, cause } = {}) {
    super(message, cause !== undefined ? { cause } : undefined);
    this.name = "PreviewSetupError";
    this.code = "ERR_PREVIEW_SETUP";
    this.portInUse = portInUse;
  }
}

function createStartupError(message, options = {}) {
  return new PreviewSetupError(message, options);
}

async function waitForPreviewListening(child, exited, closed, getLogs, signal, timeoutMs) {
  let timer;
  let onMessage;
  let onError;
  let onAbort;
  try {
    return await new Promise((resolve, reject) => {
      if (signal.aborted) {
        reject(createStartupError(`Preview aborted before readiness:\n${getLogs()}`));
        return;
      }
      const rejectOnExit = async () => {
        await waitForLogsFlush(closed);
        const logs = getLogs();
        reject(
          createStartupError(logs || `Preview exited (${child.exitCode ?? child.signalCode})`, {
            portInUse: isPortInUseError(logs),
          })
        );
      };
      if (child.exitCode !== null || child.signalCode !== null) {
        void rejectOnExit();
        return;
      }
      onMessage = (message) => {
        if (
          message &&
          typeof message === "object" &&
          message.type === "ready" &&
          Number.isInteger(message.port) &&
          message.port > 0
        ) {
          resolve(message.port);
        }
      };
      onError = (error) => {
        reject(
          error instanceof PreviewSetupError
            ? error
            : createStartupError(error instanceof Error ? error.message : String(error), { cause: error })
        );
      };
      onAbort = () => {
        reject(createStartupError(`Preview aborted before readiness:\n${getLogs()}`));
      };
      child.on("message", onMessage);
      child.once("error", onError);
      signal.addEventListener("abort", onAbort, { once: true });
      timer = setTimeout(() => {
        reject(createStartupError(`Preview did not start:\n${getLogs()}`));
      }, timeoutMs);
      timer.unref?.();
      void exited.then(rejectOnExit);
    });
  } finally {
    clearTimeout(timer);
    if (onMessage) child.off("message", onMessage);
    if (onError) child.off("error", onError);
    if (onAbort) signal.removeEventListener("abort", onAbort);
  }
}

async function waitForPreviewReady(url, headers, child, closed, getLogs, signal, attempts) {
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (signal.aborted) break;
    if (child.exitCode !== null || child.signalCode !== null) {
      await waitForLogsFlush(closed);
      throw createStartupError(getLogs() || `Preview exited (${child.exitCode ?? child.signalCode})`);
    }
    const ready = await fetch(`${url}/v1/library`, { headers, signal }).catch(() => null);
    if (ready?.ok) {
      if (signal.aborted) break;
      if (child.exitCode !== null || child.signalCode !== null) {
        await waitForLogsFlush(closed);
        throw createStartupError(getLogs() || `Preview exited (${child.exitCode ?? child.signalCode})`);
      }
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw createStartupError(
    signal.aborted ? `Preview aborted before readiness:\n${getLogs()}` : `Preview did not start:\n${getLogs()}`
  );
}

/** Return exit status and captured stderr/stdout for the preview serving targetUrl, if tracked. */
export async function describePreviewForUrl(targetUrl, { waitMs = 250 } = {}) {
  let origin;
  try {
    origin = new URL(String(targetUrl)).origin;
  } catch {
    return null;
  }
  const record = previewsByOrigin.get(origin);
  if (!record) return null;
  if (waitMs > 0) {
    let timer;
    try {
      await Promise.race([
        record.closed,
        new Promise((resolve) => {
          timer = setTimeout(resolve, waitMs);
          timer.unref?.();
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }
  const { exitCode, signalCode, pid } = record.child;
  const status =
    exitCode !== null || signalCode !== null ? `exited (code=${exitCode}, signal=${signalCode})` : "still running";
  const stderr = record.getStderr().trim();
  const stdout = record.getStdout().trim();
  const lines = [
    `Preview server diagnostics for ${origin} (pid=${pid}, ${status}, stoppedByHarness=${record.isStopped()}):`,
    `stderr:\n${stderr || "<empty>"}`,
  ];
  if (stdout) lines.push(`stdout:\n${stdout}`);
  return lines.join("\n");
}

/** Start scripts/dev.mjs for test t and return its URL; it stops when t ends, aborts or the runner dies. */
export async function startPreview(
  t,
  args = ["--mock-speed", "10"],
  headers = {},
  { attempts = 100, startRetries = DEFAULT_START_RETRIES, pickPort } = {}
) {
  if (t.signal.aborted) throw createStartupError("Preview aborted before start");
  let cache;
  try {
    cache = hasCacheDirArg(args) ? null : await preparePreviewCache(root, t.signal);
  } catch (error) {
    throw error instanceof PreviewSetupError
      ? error
      : createStartupError(error instanceof Error ? error.message : String(error), { cause: error });
  }
  const explicitPort = args.some((arg) => arg === "--port" || arg.startsWith("--port="));
  const maxStartAttempts = hasFixedPortArg(args) && !pickPort ? 1 : Math.max(1, startRetries);
  let child;
  let exited = Promise.resolve();
  let url;
  let record;
  let stopped = false;

  async function stopCurrentChild() {
    const currentChild = child;
    const currentExited = exited;
    const currentUrl = url;
    const currentRecord = record;
    child = undefined;
    exited = Promise.resolve();
    url = undefined;
    record = undefined;
    try {
      if (currentChild) {
        stop(currentChild);
        const timer = setTimeout(() => stop(currentChild, "SIGKILL"), 5_000);
        timer.unref();
        try {
          await currentExited;
        } finally {
          clearTimeout(timer);
        }
      }
    } finally {
      if (currentUrl && currentRecord && previewsByOrigin.get(currentUrl) === currentRecord) {
        previewsByOrigin.delete(currentUrl);
      }
    }
  }

  const onAbort = () => {
    if (child) stop(child);
  };

  async function shutdown() {
    if (stopped) return;
    stopped = true;
    t.signal.removeEventListener("abort", onAbort);
    try {
      await stopCurrentChild();
    } finally {
      cache?.cleanup();
    }
  }

  t.signal.addEventListener("abort", onAbort, { once: true });
  t.after(shutdown);

  try {
    for (let startAttempt = 0; startAttempt < maxStartAttempts; startAttempt++) {
      if (t.signal.aborted) throw createStartupError("Preview aborted before start");
      const portArgs = pickPort
        ? ["--port", String(await pickPort(startAttempt))]
        : explicitPort
          ? []
          : ["--port", "0"];
      if (t.signal.aborted) throw createStartupError("Preview aborted before start");
      const devArgs = ["scripts/dev.mjs", ...(cache ? ["--cache-dir", cache.dir] : []), ...args, ...portArgs];
      // Its own process group, so it can be killed whole; the IPC channel lets it exit when this runner dies.
      child = spawn(process.execPath, devArgs, {
        cwd: root,
        detached: process.platform !== "win32",
        stdio: ["ignore", "pipe", "pipe", "ipc"],
      });
      live.add(child);
      const spawned = child;
      exited = once(spawned, "exit")
        .catch(() => undefined)
        .finally(() => live.delete(spawned));
      const closed = once(child, "close").catch(() => undefined);
      let logs = "";
      let stdout = "";
      let stderr = "";
      child.stderr.on("data", (chunk) => {
        const text = String(chunk);
        stderr += text;
        logs += text;
      });
      child.stdout.on("data", (chunk) => {
        const text = String(chunk);
        stdout += text;
        logs += text;
      });
      if (t.signal.aborted) stop(child);

      let boundPort;
      try {
        boundPort = await waitForPreviewListening(
          child,
          exited,
          closed,
          () => logs,
          t.signal,
          Math.max(attempts * 100, 15_000)
        );
      } catch (error) {
        await stopCurrentChild();
        if (!t.signal.aborted && error?.portInUse && startAttempt + 1 < maxStartAttempts) {
          continue;
        }
        throw error;
      }

      url = `http://127.0.0.1:${boundPort}`;
      record = {
        child,
        closed,
        getStderr: () => stderr,
        getStdout: () => stdout,
        isStopped: () => stopped,
      };
      previewsByOrigin.set(url, record);
      await waitForPreviewReady(url, headers, child, closed, () => logs, t.signal, attempts);
      return url;
    }
    throw createStartupError("Preview failed to bind a port after retries");
  } catch (error) {
    // Clean up before rejecting so synthetic callers cannot leak a preview or hold the process open (#2133).
    await shutdown();
    throw error;
  }
}
