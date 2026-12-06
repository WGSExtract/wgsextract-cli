import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";
import { preparePreviewCache } from "./vite-cache.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const live = new Set();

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

async function freePort() {
  const socket = createServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const { port } = socket.address();
  await new Promise((resolve, reject) => socket.close((error) => (error ? reject(error) : resolve())));
  return port;
}

function hasCacheDirArg(args) {
  return args.some((arg) => arg === "--cache-dir" || arg.startsWith("--cache-dir="));
}

async function waitForPreviewReady(url, headers, child, exited, getLogs, signal, attempts) {
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (signal.aborted) break;
    if (child.exitCode !== null || child.signalCode !== null) {
      await exited;
      throw new Error(getLogs() || `Preview exited (${child.exitCode ?? child.signalCode})`);
    }
    const ready = await fetch(`${url}/v1/library`, { headers, signal }).catch(() => null);
    if (ready?.ok) {
      if (signal.aborted) break;
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(
    signal.aborted ? `Preview aborted before readiness:\n${getLogs()}` : `Preview did not start:\n${getLogs()}`
  );
}

/** Start scripts/dev.mjs for test t and return its URL; it stops when t ends, aborts or the runner dies. */
export async function startPreview(t, args = ["--mock-speed", "10"], headers = {}, { attempts = 100 } = {}) {
  if (t.signal.aborted) throw new Error("Preview aborted before start");
  const cache = hasCacheDirArg(args) ? null : await preparePreviewCache(root, t.signal);
  let child;
  let exited = Promise.resolve();
  let stopped = false;
  async function shutdown() {
    if (stopped) return;
    stopped = true;
    try {
      if (child) {
        stop(child);
        const timer = setTimeout(() => stop(child, "SIGKILL"), 5_000);
        timer.unref();
        try {
          await exited;
        } finally {
          clearTimeout(timer);
        }
      }
    } finally {
      cache?.cleanup();
    }
  }
  try {
    const port = await freePort();
    const url = `http://127.0.0.1:${port}`;
    const devArgs = ["scripts/dev.mjs", "--port", String(port), ...(cache ? ["--cache-dir", cache.dir] : []), ...args];
    // Its own process group, so it can be killed whole; the IPC channel lets it exit when this runner dies.
    child = spawn(process.execPath, devArgs, {
      cwd: root,
      detached: process.platform !== "win32",
      stdio: ["ignore", "pipe", "pipe", "ipc"],
    });
    live.add(child);
    exited = once(child, "exit").finally(() => live.delete(child));
    let logs = "";
    child.stderr.on("data", (chunk) => {
      logs += chunk;
    });
    child.stdout.on("data", (chunk) => {
      logs += chunk;
    });
    t.signal.addEventListener("abort", () => stop(child), { once: true });
    t.after(shutdown);
    await waitForPreviewReady(url, headers, child, exited, () => logs, t.signal, attempts);
    return url;
  } catch (error) {
    // Clean up before rejecting so synthetic callers cannot leak a preview or hold the process open (#2133).
    await shutdown();
    throw error;
  }
}
