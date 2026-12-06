import { spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { once } from "node:events";
import {
  copyFileSync,
  cpSync,
  existsSync,
  linkSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { hostname } from "node:os";
import path from "node:path";

const SEED_VERSION = "v1";
const LOCK_STALE_MS = 60_000;
const LOCK_TIMEOUT_MS = 90_000;
const STALE_RUN_OTHER_HOST_MS = 3_600_000;
const STALE_SEED_MS = 300_000;

const activeRunDirs = new Set();
let runSeq = 0;
let pruned = false;

process.on("exit", () => {
  for (const dir of activeRunDirs) {
    rmSync(dir, { recursive: true, force: true });
  }
});

function sha256(text) {
  return createHash("sha256").update(text).digest("hex");
}

function readOptional(filePath) {
  try {
    return readFileSync(filePath, "utf8");
  } catch {
    return "";
  }
}

export function rootCacheTag(root) {
  return sha256(path.resolve(root)).slice(0, 8);
}

export function cacheSeedPath(root) {
  const resolvedRoot = path.resolve(root);
  const tag = rootCacheTag(resolvedRoot);
  const stamp = sha256(
    JSON.stringify({
      version: SEED_VERSION,
      root: resolvedRoot,
      lockfile: readOptional(path.join(resolvedRoot, "package-lock.json")),
      viteConfig: readOptional(path.join(resolvedRoot, "vite.config.js")),
      svelteConfig: readOptional(path.join(resolvedRoot, "svelte.config.js")),
    })
  ).slice(0, 16);
  return path.join(resolvedRoot, "node_modules", `.vite-test-seed-${tag}-${stamp}`);
}

export function isSeedReady(dir) {
  return existsSync(path.join(dir, "deps", "_metadata.json")) && existsSync(path.join(dir, "_svelte_metadata.json"));
}

function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

function isOwnerDead(dir, otherHostStaleMs, missingOwnerStaleMs) {
  let stats;
  try {
    stats = statSync(dir);
  } catch {
    return false;
  }
  const ageMs = Date.now() - stats.mtimeMs;
  try {
    const owner = JSON.parse(readFileSync(path.join(dir, ".owner.json"), "utf8"));
    if (owner.hostname === hostname()) return !isPidAlive(owner.pid);
    return ageMs > otherHostStaleMs;
  } catch {
    return ageMs > missingOwnerStaleMs;
  }
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error("Preview cache preparation aborted"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(new Error("Preview cache preparation aborted"));
    }
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function stopChild(child, signal = "SIGTERM") {
  if (child.exitCode !== null || child.signalCode !== null) return;
  try {
    if (process.platform === "win32")
      spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
    else process.kill(-child.pid, signal);
  } catch {
    // Already gone.
  }
}

async function withSeedLock(lockDir, signal, fn) {
  const deadline = Date.now() + LOCK_TIMEOUT_MS;
  while (true) {
    if (signal?.aborted) throw new Error("Preview cache preparation aborted");
    try {
      mkdirSync(lockDir);
      break;
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
      if (isOwnerDead(lockDir, LOCK_STALE_MS, 5_000)) {
        rmSync(lockDir, { recursive: true, force: true });
        continue;
      }
      if (Date.now() >= deadline) {
        throw new Error(`Timed out waiting for Vite cache seed lock: ${lockDir}`, { cause: error });
      }
      await sleep(50, signal);
    }
  }
  try {
    writeFileSync(path.join(lockDir, ".owner.json"), JSON.stringify({ hostname: hostname(), pid: process.pid }));
    return await fn();
  } finally {
    rmSync(lockDir, { recursive: true, force: true });
  }
}

async function runWarmCache(root, stagingDir, signal) {
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--warm-cache", "--cache-dir", stagingDir], {
    cwd: root,
    detached: process.platform !== "win32",
    stdio: ["ignore", "pipe", "pipe", "ipc"],
  });
  let logs = "";
  child.stdout.on("data", (chunk) => {
    logs += chunk;
  });
  child.stderr.on("data", (chunk) => {
    logs += chunk;
  });
  const onAbort = () => stopChild(child);
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    const [code, exitSignal] = await once(child, "exit");
    if (signal?.aborted) throw new Error("Preview cache warm aborted");
    if (code !== 0 || !isSeedReady(stagingDir)) {
      throw new Error(`Failed to warm Vite dependency cache (code=${code}, signal=${exitSignal}):\n${logs}`);
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    stopChild(child, "SIGKILL");
  }
}

async function commitStagingSeed(stagingDir, seedDir) {
  for (let attempt = 0; attempt < 5; attempt++) {
    if (isSeedReady(seedDir)) return;
    try {
      renameSync(stagingDir, seedDir);
      return;
    } catch (error) {
      if (isSeedReady(seedDir)) return;
      if (attempt === 4 || (error?.code !== "EPERM" && error?.code !== "EACCES")) throw error;
      await sleep(50);
    }
  }
}

function pruneStaleEntries(root, currentSeedDir) {
  if (pruned) return;
  pruned = true;
  const nodeModules = path.join(path.resolve(root), "node_modules");
  const tag = rootCacheTag(root);
  const runPrefix = `.vite-test-run-${tag}-`;
  const seedPrefix = `.vite-test-seed-${tag}-`;
  const currentSeedName = path.basename(currentSeedDir);
  const currentLockName = `${currentSeedName}.lock`;
  let entries;
  try {
    entries = readdirSync(nodeModules, { withFileTypes: true });
  } catch {
    return;
  }
  const now = Date.now();
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    const fullPath = path.join(nodeModules, entry.name);
    if (entry.name.startsWith(runPrefix)) {
      if (activeRunDirs.has(fullPath)) continue;
      if (isOwnerDead(fullPath, STALE_RUN_OTHER_HOST_MS, 60_000)) {
        rmSync(fullPath, { recursive: true, force: true });
      }
    } else if (entry.name.startsWith(seedPrefix) && entry.name !== currentSeedName && entry.name !== currentLockName) {
      try {
        if (now - statSync(fullPath).mtimeMs > STALE_SEED_MS) {
          rmSync(fullPath, { recursive: true, force: true });
        }
      } catch {
        // Ignore entries removed concurrently.
      }
    }
  }
}

function cloneSeedToRunDir(seedDir, runDir) {
  const srcDeps = path.join(seedDir, "deps");
  const dstDeps = path.join(runDir, "deps");
  mkdirSync(dstDeps, { recursive: true });
  // Copy _svelte_metadata.json (never hardlink) because vite-plugin-svelte overwrites it in place on startup.
  copyFileSync(path.join(seedDir, "_svelte_metadata.json"), path.join(runDir, "_svelte_metadata.json"));
  for (const entry of readdirSync(srcDeps, { withFileTypes: true })) {
    const src = path.join(srcDeps, entry.name);
    const dst = path.join(dstDeps, entry.name);
    if (entry.isDirectory()) {
      cpSync(src, dst, { recursive: true });
    } else {
      try {
        linkSync(src, dst);
      } catch {
        copyFileSync(src, dst);
      }
    }
  }
  writeFileSync(path.join(runDir, ".owner.json"), JSON.stringify({ hostname: hostname(), pid: process.pid }));
}

/**
 * Prepare an isolated Vite cacheDir for a single preview server (#2156).
 * Warms an immutable per-checkout-root seed cache once under a lock, then clones it via hardlinks (~2 ms).
 */
export async function preparePreviewCache(root, signal, { seedDir: customSeedDir } = {}) {
  const resolvedRoot = path.resolve(root);
  const seedDir = customSeedDir ? path.resolve(resolvedRoot, customSeedDir) : cacheSeedPath(resolvedRoot);
  if (!customSeedDir) pruneStaleEntries(resolvedRoot, seedDir);

  if (!isSeedReady(seedDir)) {
    const lockDir = `${seedDir}.lock`;
    await withSeedLock(lockDir, signal, async () => {
      if (isSeedReady(seedDir)) return;
      const stagingDir = `${seedDir}.tmp-${process.pid}-${randomBytes(3).toString("hex")}`;
      try {
        await runWarmCache(resolvedRoot, stagingDir, signal);
        await commitStagingSeed(stagingDir, seedDir);
      } finally {
        rmSync(stagingDir, { recursive: true, force: true });
      }
    });
  }

  const tag = rootCacheTag(resolvedRoot);
  const runDir = path.join(
    resolvedRoot,
    "node_modules",
    `.vite-test-run-${tag}-${process.pid}-${++runSeq}-${randomBytes(3).toString("hex")}`
  );
  activeRunDirs.add(runDir);
  try {
    cloneSeedToRunDir(seedDir, runDir);
  } catch (error) {
    activeRunDirs.delete(runDir);
    rmSync(runDir, { recursive: true, force: true });
    throw error;
  }
  return {
    dir: runDir,
    cleanup() {
      activeRunDirs.delete(runDir);
      rmSync(runDir, { recursive: true, force: true });
    },
  };
}
