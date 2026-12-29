import { spawn } from "node:child_process";
import { captureViewerGroups } from "./viewer-process-groups.mjs";

/** On timeout, freeze launches and kill every owned group, including Chromium. */
export async function runViewerVerification(args, { cwd, timeout = 170000, signal, onOutput } = {}) {
  const child = spawn(process.execPath, args, {
    cwd, detached: process.platform !== "win32", windowsHide: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  const closed = new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("close", resolve);
  });
  const stopFailed = Promise.withResolvers();
  const chunks = [];
  for (const stream of [child.stdout, child.stderr]) stream.on("data", chunk => {
    chunks.push(chunk);
    onOutput?.(chunk.toString());
  });
  let cancelled = false;
  let shutdown;
  const stop = () => {
    if (cancelled || !child.pid) return;
    cancelled = true;
    shutdown = (async () => {
      if (process.platform === "win32") {
        const killer = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
        await new Promise((resolve, reject) => {
          killer.once("error", reject);
          killer.once("close", (code) => code === 0 ? resolve() : reject(new Error(`taskkill exited ${code}`)));
        });
        return null;
      }
      const groups = await captureViewerGroups(child.pid);
      groups.kill();
      return groups;
    })().catch(async (error) => {
      child.kill("SIGTERM");
      let fallbackTimer;
      try {
        await Promise.race([closed, new Promise((_, reject) => {
          fallbackTimer = setTimeout(() => {
            child.kill("SIGKILL");
            child.stdout.destroy();
            child.stderr.destroy();
            child.unref();
            reject(new Error("Verifier did not close after shutdown failed", { cause: error }));
          }, 5_000);
        })]);
      } finally {
        clearTimeout(fallbackTimer);
      }
      throw error;
    });
    // Observe stop errors immediately, including when the child never closes.
    void shutdown.catch(stopFailed.reject);
  };
  const timer = setTimeout(stop, timeout);
  signal?.addEventListener("abort", stop, { once: true });
  if (signal?.aborted) stop();
  try {
    const code = await Promise.race([closed, stopFailed.promise]);
    if (shutdown) {
      const groups = await shutdown;
      await groups?.wait();
    }
    const output = Buffer.concat(chunks).toString();
    if (cancelled) throw new Error(`Offline verification cancelled or timed out.\n${output}`);
    if (code !== 0) throw new Error(`Offline verification exited ${code}.\n${output}`);
    return output;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
}
