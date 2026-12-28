import { spawn } from "node:child_process";
import { once } from "node:events";
import { fileURLToPath } from "node:url";
import { preparePreviewBundle } from "./preview-bundle.mjs";
import { preparePreviewCache, stopChildProcess } from "./vite-cache.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const live = new Set();
const previewsByOrigin = new Map();
const pooledPreviews = new Map();
const DEFAULT_START_RETRIES = 5;
let resetSeq = 0;

// Stop the preview and everything it started, even if its test hangs or times out (#2011).
function stop(child, signal = "SIGTERM") {
  stopChildProcess(child, signal);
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

function hasBundleDirArg(args) {
  return args.some((arg) => arg === "--bundle-dir" || arg.startsWith("--bundle-dir="));
}

function isRealApiArgs(args) {
  return args.some((arg, index) => (arg === "--api" && args[index + 1] === "real") || arg === "--api=real");
}

function hasFixedPortArg(args) {
  return args.some(
    (arg, index) => (arg === "--port" && args[index + 1] !== "0") || (arg.startsWith("--port=") && arg !== "--port=0")
  );
}

async function shutdownPooledPreviews() {
  const entries = [];
  for (const list of pooledPreviews.values()) entries.push(...list);
  pooledPreviews.clear();
  await Promise.all(entries.map((entry) => entry.shutdown().catch(() => undefined)));
}

const canPoolInProcess = Boolean(process.env.NODE_TEST_CONTEXT && process.argv[1]);

if (canPoolInProcess) {
  const { after } = await import("node:test");
  after(shutdownPooledPreviews);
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
  const intervalMs = 25;
  const maxAttempts = attempts === 100 ? 400 : attempts;
  const readinessSignal = globalThis.AbortSignal.any([
    signal,
    globalThis.AbortSignal.timeout(Math.max(maxAttempts * intervalMs, 15_000)),
  ]);
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    if (readinessSignal.aborted) break;
    if (child.exitCode !== null || child.signalCode !== null) {
      await waitForLogsFlush(closed);
      throw createStartupError(getLogs() || `Preview exited (${child.exitCode ?? child.signalCode})`);
    }
    const ready = await fetch(`${url}/v1/library`, { headers, signal: readinessSignal }).catch(() => null);
    await ready?.body?.cancel();
    if (ready?.ok) {
      if (signal.aborted) break;
      if (child.exitCode !== null || child.signalCode !== null) {
        await waitForLogsFlush(closed);
        throw createStartupError(getLogs() || `Preview exited (${child.exitCode ?? child.signalCode})`);
      }
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  throw createStartupError(
    signal.aborted ? `Preview aborted before readiness:\n${getLogs()}` : `Preview did not start:\n${getLogs()}`
  );
}

async function resetMockPreview(child, signal) {
  if (child.exitCode !== null || child.signalCode !== null || !child.connected) {
    throw createStartupError("Preview exited before reset");
  }
  const id = ++resetSeq;
  return await new Promise((resolve, reject) => {
    let timer;
    const cleanup = () => {
      clearTimeout(timer);
      child.off("message", onMessage);
      child.off("exit", onExit);
      signal?.removeEventListener("abort", onAbort);
    };
    const onMessage = (message) => {
      if (message && typeof message === "object" && message.type === "reset-done" && message.id === id) {
        cleanup();
        resolve();
      }
    };
    const onExit = () => {
      cleanup();
      reject(createStartupError("Preview exited during reset"));
    };
    const onAbort = () => {
      cleanup();
      reject(createStartupError("Preview reset aborted"));
    };
    child.on("message", onMessage);
    child.once("exit", onExit);
    signal?.addEventListener("abort", onAbort, { once: true });
    timer = setTimeout(() => {
      cleanup();
      reject(createStartupError("Timed out resetting mock preview"));
    }, 5_000);
    timer.unref?.();
    child.send({ type: "reset", id });
  });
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

async function spawnPreview(
  signal,
  args,
  headers,
  { attempts = 100, startRetries = DEFAULT_START_RETRIES, pickPort, dev = false, env = {} } = {}
) {
  if (signal.aborted) throw createStartupError("Preview aborted before start");
  const useBundle = !dev && !hasCacheDirArg(args) && !hasBundleDirArg(args);
  let cache = null;
  let bundleDir = null;
  try {
    if (useBundle) {
      bundleDir = await preparePreviewBundle(root, signal);
    } else if (!hasCacheDirArg(args) && !hasBundleDirArg(args)) {
      cache = await preparePreviewCache(root, signal);
    }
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
  let shutdownPromise = null;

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
        let killTimer;
        let exitTimer;
        try {
          await new Promise((resolve, reject) => {
            let settled = false;
            const done = (fn, value) => {
              if (settled) return;
              settled = true;
              clearTimeout(killTimer);
              clearTimeout(exitTimer);
              fn(value);
            };
            killTimer = setTimeout(() => {
              try {
                stop(currentChild, "SIGKILL");
              } catch (error) {
                done(reject, error);
              }
            }, 5_000);
            killTimer.unref();
            exitTimer = setTimeout(() => {
              done(reject, new Error(`Preview child (pid=${String(currentChild.pid)}) did not exit after SIGKILL`));
            }, 10_000);
            exitTimer.unref();
            Promise.resolve(currentExited).then(
              () => done(resolve),
              (error) => done(reject, error)
            );
          });
        } finally {
          clearTimeout(killTimer);
          clearTimeout(exitTimer);
        }
      }
    } finally {
      if (currentUrl && currentRecord && previewsByOrigin.get(currentUrl) === currentRecord) {
        previewsByOrigin.delete(currentUrl);
      }
    }
  }

  function abortChild() {
    if (child) stop(child);
  }

  function shutdown() {
    if (!shutdownPromise) {
      stopped = true;
      shutdownPromise = (async () => {
        try {
          await stopCurrentChild();
        } finally {
          cache?.cleanup();
        }
      })();
    }
    return shutdownPromise;
  }

  const onStartupAbort = () => {
    abortChild();
  };
  signal.addEventListener("abort", onStartupAbort, { once: true });

  try {
    for (let startAttempt = 0; startAttempt < maxStartAttempts; startAttempt++) {
      if (signal.aborted) throw createStartupError("Preview aborted before start");
      const portArgs = pickPort
        ? ["--port", String(await pickPort(startAttempt))]
        : explicitPort
          ? []
          : ["--port", "0"];
      if (signal.aborted) throw createStartupError("Preview aborted before start");
      const modeArgs = bundleDir ? ["--bundle-dir", bundleDir] : cache ? ["--cache-dir", cache.dir] : [];
      const devArgs = ["scripts/dev.mjs", ...modeArgs, ...args, ...portArgs];
      // Its own process group, so it can be killed whole; the IPC channel lets it exit when this runner dies.
      child = spawn(process.execPath, devArgs, {
        cwd: root,
        env: { ...process.env, WGSE_DEV_BUILD: "0", ...env },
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
      if (signal.aborted) stop(child);

      let boundPort;
      try {
        boundPort = await waitForPreviewListening(
          child,
          exited,
          closed,
          () => logs,
          signal,
          Math.max(attempts * 100, 15_000)
        );
      } catch (error) {
        await stopCurrentChild();
        if (!signal.aborted && error?.portInUse && startAttempt + 1 < maxStartAttempts) {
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
      await waitForPreviewReady(url, headers, child, closed, () => logs, signal, attempts);
      signal.removeEventListener("abort", onStartupAbort);
      return { url, child, abort: abortChild, shutdown };
    }
    throw createStartupError("Preview failed to bind a port after retries");
  } catch (error) {
    signal.removeEventListener("abort", onStartupAbort);
    // Clean up before rejecting so synthetic callers cannot leak a preview or hold the process open (#2133).
    await shutdown();
    throw error;
  }
}

/** Start scripts/dev.mjs for test t and return its URL; it stops when t ends, aborts or the runner dies. */
export async function startPreview(
  t,
  args = ["--mock-speed", "10"],
  headers = {},
  { attempts = 100, startRetries = DEFAULT_START_RETRIES, pickPort, dev = false, reuse = true, env } = {}
) {
  if (t.signal.aborted) throw createStartupError("Preview aborted before start");
  const useBundle = !dev && !hasCacheDirArg(args) && !hasBundleDirArg(args);
  const hasCustomEnv = Boolean(env && Object.keys(env).length > 0);
  const canReuse =
    reuse &&
    useBundle &&
    canPoolInProcess &&
    typeof t?.test === "function" &&
    !hasFixedPortArg(args) &&
    !pickPort &&
    !isRealApiArgs(args) &&
    !hasCustomEnv &&
    Object.keys(headers).length === 0;

  if (canReuse) {
    const normalizedArgs = args.filter((arg) => arg !== "--warm-app");
    const key = JSON.stringify(normalizedArgs);
    const pool = pooledPreviews.get(key) ?? [];
    if (!pooledPreviews.has(key)) pooledPreviews.set(key, pool);

    const claim = (entry) => {
      entry.inUse = true;
      let evicted = false;
      const evict = () => {
        if (evicted) return;
        evicted = true;
        const index = pool.indexOf(entry);
        if (index >= 0) pool.splice(index, 1);
      };
      const onAbort = () => {
        evict();
        entry.abort();
      };
      t.signal.addEventListener("abort", onAbort, { once: true });
      t.after(async () => {
        t.signal.removeEventListener("abort", onAbort);
        if (evicted || entry.child.exitCode !== null || entry.child.signalCode !== null || !entry.child.connected) {
          evict();
          await entry.shutdown();
        } else {
          entry.inUse = false;
        }
      });
      return entry.url;
    };

    for (const candidate of pool.slice().reverse()) {
      if (!pool.includes(candidate)) continue;
      if (candidate.inUse) continue;
      candidate.inUse = true;
      try {
        await resetMockPreview(candidate.child, t.signal);
        return claim(candidate);
      } catch {
        const index = pool.indexOf(candidate);
        if (index >= 0) pool.splice(index, 1);
        await candidate.shutdown().catch(() => undefined);
      }
    }

    const instance = await spawnPreview(t.signal, normalizedArgs, headers, {
      attempts,
      startRetries,
      pickPort,
      dev: false,
    });
    const entry = { ...instance, inUse: true };
    pool.push(entry);
    return claim(entry);
  }

  const instance = await spawnPreview(t.signal, args, headers, {
    attempts,
    startRetries,
    pickPort,
    dev,
    env,
  });
  const onAbort = () => {
    instance.abort();
  };
  t.signal.addEventListener("abort", onAbort, { once: true });
  t.after(async () => {
    t.signal.removeEventListener("abort", onAbort);
    await instance.shutdown();
  });
  return instance.url;
}
