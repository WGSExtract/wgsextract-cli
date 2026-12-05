import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";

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

process.on("exit", () => {
  for (const child of live) stop(child, "SIGKILL");
});

async function freePort() {
  const socket = createServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const { port } = socket.address();
  await new Promise((resolve, reject) => socket.close((error) => (error ? reject(error) : resolve())));
  return port;
}

/** Start scripts/dev.mjs for test t and return its URL; it stops when t ends, aborts or the runner dies. */
export async function startPreview(t, args = ["--mock-speed", "10"], headers = {}) {
  const port = await freePort();
  const url = `http://127.0.0.1:${port}`;
  // Its own process group, so it can be killed whole; the IPC channel lets it exit when this runner dies.
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--port", String(port), ...args], {
    cwd: root,
    detached: process.platform !== "win32",
    stdio: ["ignore", "pipe", "pipe", "ipc"],
  });
  live.add(child);
  const exited = once(child, "exit").finally(() => live.delete(child));
  let logs = "";
  child.stderr.on("data", (chunk) => {
    logs += chunk;
  });
  child.stdout.on("data", (chunk) => {
    logs += chunk;
  });
  t.signal.addEventListener("abort", () => stop(child), { once: true });
  t.after(async () => {
    stop(child);
    const timer = setTimeout(() => stop(child, "SIGKILL"), 5_000);
    await exited;
    clearTimeout(timer);
  });
  for (let attempt = 0; attempt < 100; attempt++) {
    if (child.exitCode !== null) throw new Error(logs);
    const ready = await fetch(`${url}/v1/library`, { headers }).catch(() => null);
    if (ready?.ok) return url;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Preview did not start:\n${logs}`);
}
