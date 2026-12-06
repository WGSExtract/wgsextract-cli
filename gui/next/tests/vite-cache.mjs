import { spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { once } from "node:events";
import {
  closeSync,
  copyFileSync,
  cpSync,
  existsSync,
  linkSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { hostname } from "node:os";
import path from "node:path";

const SEED_VERSION = "v1";
const LOCK_STALE_MS = 60_000;
const RECLAIM_STALE_MS = 15_000;
const MISSING_OWNER_STALE_MS = 5_000;
const LOCK_TIMEOUT_MS = 90_000;
const STALE_RUN_OTHER_HOST_MS = 3_600_000;
const MISSING_RUN_OWNER_STALE_MS = 60_000;
const STALE_SEED_MS = 300_000;
const STALE_TOMBSTONE_MS = 60_000;

const activeRunDirs = new Map();
const activeSeedLocks = new Map();
const heldLockTokens = new Set();
let runSeq = 0;
let pruned = false;

process.on("exit", () => {
  for (const [dir, token] of activeRunDirs) {
    removeOwnedRunDir(dir, token);
  }
  activeRunDirs.clear();
  for (const [lockPath, token] of activeSeedLocks) {
    try {
      tryUnlinkOwnedLockSync(lockPath, token);
    } catch {
      // Ignore cleanup errors during process exit.
    }
  }
  activeSeedLocks.clear();
  heldLockTokens.clear();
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

function isWindowsBusy(error) {
  return process.platform === "win32" && ["EPERM", "EACCES", "EBUSY"].includes(error?.code ?? "");
}

function createOwnerRecord() {
  return {
    token: randomBytes(12).toString("hex"),
    hostname: hostname(),
    pid: process.pid,
    startedAt: Date.now(),
  };
}

function parseOwner(raw) {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    if (typeof parsed.hostname !== "string" || !Number.isInteger(parsed.pid)) return null;
    return {
      token: typeof parsed.token === "string" && parsed.token.length > 0 ? parsed.token : null,
      hostname: parsed.hostname,
      pid: parsed.pid,
      startedAt: typeof parsed.startedAt === "number" ? parsed.startedAt : null,
    };
  } catch {
    return null;
  }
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

function readDirOwner(dir) {
  try {
    return parseOwner(readFileSync(path.join(dir, ".owner.json"), "utf8"));
  } catch {
    return null;
  }
}

function isOwnerStale(owner, ageMs, otherHostStaleMs, missingOwnerStaleMs, isHeldLocally) {
  if (!owner) return ageMs > missingOwnerStaleMs;
  if (owner.hostname.toLowerCase() === hostname().toLowerCase()) {
    if (owner.pid === process.pid) {
      return !owner.token || !isHeldLocally(owner.token);
    }
    return !isPidAlive(owner.pid);
  }
  return ageMs > otherHostStaleMs;
}

function readLockState(lockPath) {
  let stats;
  try {
    stats = statSync(lockPath);
  } catch (error) {
    if (error?.code === "ENOENT") return { status: "missing" };
    if (isWindowsBusy(error)) return { status: "busy" };
    throw error;
  }
  const ageMs = Date.now() - stats.mtimeMs;
  if (stats.isDirectory()) {
    return {
      status: "present",
      isDir: true,
      ino: stats.ino,
      mtimeMs: stats.mtimeMs,
      ageMs,
      owner: readDirOwner(lockPath),
    };
  }
  try {
    const owner = parseOwner(readFileSync(lockPath, "utf8"));
    return { status: "present", isDir: false, ino: stats.ino, mtimeMs: stats.mtimeMs, ageMs, owner };
  } catch (error) {
    if (error?.code === "ENOENT") return { status: "missing" };
    if (isWindowsBusy(error)) return { status: "busy" };
    return { status: "present", isDir: false, ino: stats.ino, mtimeMs: stats.mtimeMs, ageMs, owner: null };
  }
}

function isLockStateStale(state, otherHostStaleMs, missingOwnerStaleMs) {
  if (state.status !== "present") return false;
  return isOwnerStale(state.owner, state.ageMs, otherHostStaleMs, missingOwnerStaleMs, (token) =>
    heldLockTokens.has(token)
  );
}

function sameLockIdentity(a, b) {
  if (a.status !== "present" || b.status !== "present") return false;
  if (a.isDir !== b.isDir || a.ino !== b.ino || a.mtimeMs !== b.mtimeMs) return false;
  if (a.owner === null || b.owner === null) return a.owner === b.owner;
  return (
    a.owner.token === b.owner.token &&
    a.owner.pid === b.owner.pid &&
    a.owner.hostname === b.owner.hostname &&
    a.owner.startedAt === b.owner.startedAt
  );
}

function ownsLockFile(lockPath, expectedToken) {
  const state = readLockState(lockPath);
  return state.status === "present" && !state.isDir && state.owner?.token === expectedToken;
}

function tryUnlinkOwnedLockSync(lockPath, expectedToken) {
  const state = readLockState(lockPath);
  if (state.status === "missing") return "gone";
  if (state.status === "busy") return "busy";
  if (state.isDir || state.owner?.token !== expectedToken) return "not-owned";
  try {
    unlinkSync(lockPath);
    return "removed";
  } catch (error) {
    if (error?.code === "ENOENT") return "gone";
    if (isWindowsBusy(error)) return "busy";
    throw error;
  }
}

async function releaseLockFile(lockPath, expectedToken) {
  try {
    for (let attempt = 0; attempt < 20; attempt++) {
      const result = tryUnlinkOwnedLockSync(lockPath, expectedToken);
      if (result !== "busy") return;
      await sleep(20);
    }
  } finally {
    if (activeSeedLocks.get(lockPath) === expectedToken) {
      activeSeedLocks.delete(lockPath);
    }
    heldLockTokens.delete(expectedToken);
  }
}

function makeTombstonePath(targetPath) {
  return `${targetPath}.tombstone-${process.pid}-${randomBytes(4).toString("hex")}`;
}

function removeStaleEntryByTombstone(targetPath, expectedState) {
  const latest = readLockState(targetPath);
  if (!sameLockIdentity(latest, expectedState)) return false;
  const tombstone = makeTombstonePath(targetPath);
  try {
    renameSync(targetPath, tombstone);
  } catch (error) {
    if (error?.code === "ENOENT" || isWindowsBusy(error)) return false;
    throw error;
  }
  try {
    rmSync(tombstone, { recursive: true, force: true });
  } catch {
    // Best-effort cleanup; orphaned tombstones are reaped on a later run.
  }
  return true;
}

function tryAcquireLockFile(lockPath, owner) {
  const payload = JSON.stringify(owner);
  heldLockTokens.add(owner.token);
  let fd;
  try {
    fd = openSync(lockPath, "wx");
  } catch (error) {
    heldLockTokens.delete(owner.token);
    if (error?.code === "EEXIST" || error?.code === "EISDIR" || isWindowsBusy(error)) {
      return false;
    }
    throw error;
  }
  try {
    writeFileSync(fd, payload, "utf8");
  } catch (error) {
    closeSync(fd);
    fd = undefined;
    tryUnlinkOwnedLockSync(lockPath, owner.token);
    heldLockTokens.delete(owner.token);
    throw error;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
  // Verify ownership after write in case this process stalled before writing the payload.
  if (ownsLockFile(lockPath, owner.token)) {
    activeSeedLocks.set(lockPath, owner.token);
    return true;
  }
  heldLockTokens.delete(owner.token);
  return false;
}

async function tryReclaimStaleLock(lockPath, owner, otherHostStaleMs, missingOwnerStaleMs) {
  const initialState = readLockState(lockPath);
  if (!isLockStateStale(initialState, otherHostStaleMs, missingOwnerStaleMs)) {
    return false;
  }
  // Serialize stale-lock reclamation through a dedicated reclaim guard so two runners cannot
  // both see the same stale lock and have the slower runner remove the faster runner's live lock.
  const reclaimPath = `${lockPath}.reclaim`;
  const reclaimOwner = createOwnerRecord();
  if (!tryAcquireLockFile(reclaimPath, reclaimOwner)) {
    const guardState = readLockState(reclaimPath);
    if (isLockStateStale(guardState, RECLAIM_STALE_MS, missingOwnerStaleMs)) {
      removeStaleEntryByTombstone(reclaimPath, guardState);
    }
    return false;
  }
  try {
    const currentState = readLockState(lockPath);
    if (!isLockStateStale(currentState, otherHostStaleMs, missingOwnerStaleMs)) {
      return false;
    }
    if (!ownsLockFile(reclaimPath, reclaimOwner.token)) {
      return false;
    }
    if (!removeStaleEntryByTombstone(lockPath, currentState)) {
      return false;
    }
    return tryAcquireLockFile(lockPath, owner);
  } finally {
    await releaseLockFile(reclaimPath, reclaimOwner.token);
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

export async function withSeedLock(lockPath, signal, fn) {
  mkdirSync(path.dirname(lockPath), { recursive: true });
  const deadline = Date.now() + LOCK_TIMEOUT_MS;
  let owner;
  while (true) {
    if (signal?.aborted) throw new Error("Preview cache preparation aborted");
    owner = createOwnerRecord();
    if (tryAcquireLockFile(lockPath, owner)) break;
    if (await tryReclaimStaleLock(lockPath, owner, LOCK_STALE_MS, MISSING_OWNER_STALE_MS)) break;
    if (Date.now() >= deadline) {
      throw new Error(`Timed out waiting for Vite cache seed lock: ${lockPath}`);
    }
    await sleep(50, signal);
  }
  try {
    return await fn({
      owner,
      verifyOwnership: () => ownsLockFile(lockPath, owner.token),
    });
  } finally {
    await releaseLockFile(lockPath, owner.token);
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

async function commitStagingSeed(stagingDir, seedDir, verifyOwnership) {
  for (let attempt = 0; attempt < 5; attempt++) {
    if (isSeedReady(seedDir)) return;
    if (!verifyOwnership()) {
      throw new Error(`Lost Vite cache seed lock before committing ${seedDir}`);
    }
    try {
      renameSync(stagingDir, seedDir);
      return;
    } catch (error) {
      if (isSeedReady(seedDir)) return;
      if ((error?.code === "EEXIST" || error?.code === "ENOTEMPTY") && existsSync(seedDir)) {
        const tombstone = makeTombstonePath(seedDir);
        try {
          renameSync(seedDir, tombstone);
          rmSync(tombstone, { recursive: true, force: true });
        } catch {
          // Retry below if another process moved or removed the partial directory.
        }
      } else if (attempt === 4 || !isWindowsBusy(error)) {
        throw error;
      }
      await sleep(50);
    }
  }
}

function isRunDirOwnerStale(dir, otherHostStaleMs, missingOwnerStaleMs) {
  if (activeRunDirs.has(dir)) return false;
  let stats;
  try {
    stats = statSync(dir);
  } catch {
    return false;
  }
  if (!stats.isDirectory()) return false;
  return isOwnerStale(
    readDirOwner(dir),
    Date.now() - stats.mtimeMs,
    otherHostStaleMs,
    missingOwnerStaleMs,
    (token) => activeRunDirs.get(dir) === token
  );
}

function pruneStaleRunDir(fullPath) {
  if (!isRunDirOwnerStale(fullPath, STALE_RUN_OTHER_HOST_MS, MISSING_RUN_OWNER_STALE_MS)) return;
  const tombstone = makeTombstonePath(fullPath);
  try {
    // Recheck ownership right before atomically moving aside so concurrent pruners never race on rmSync.
    if (!isRunDirOwnerStale(fullPath, STALE_RUN_OTHER_HOST_MS, MISSING_RUN_OWNER_STALE_MS)) return;
    renameSync(fullPath, tombstone);
  } catch {
    return;
  }
  try {
    rmSync(tombstone, { recursive: true, force: true });
  } catch {
    // Best-effort cleanup; orphaned tombstones are reaped on a later run.
  }
}

function pruneStaleSeedEntry(fullPath, now) {
  try {
    if (now - statSync(fullPath).mtimeMs <= STALE_SEED_MS) return;
  } catch {
    return;
  }
  const tombstone = makeTombstonePath(fullPath);
  try {
    renameSync(fullPath, tombstone);
  } catch {
    return;
  }
  try {
    rmSync(tombstone, { recursive: true, force: true });
  } catch {
    // Best-effort cleanup; orphaned tombstones are reaped on a later run.
  }
}

export function pruneStaleEntries(root, currentSeedDir, { force = false } = {}) {
  if (pruned && !force) return;
  pruned = true;
  const nodeModules = path.join(path.resolve(root), "node_modules");
  const tag = rootCacheTag(root);
  const runPrefix = `.vite-test-run-${tag}-`;
  const seedPrefix = `.vite-test-seed-${tag}-`;
  const currentSeedName = path.basename(currentSeedDir);
  const protectedSeedNames = new Set([currentSeedName, `${currentSeedName}.lock`, `${currentSeedName}.lock.reclaim`]);
  let entries;
  try {
    entries = readdirSync(nodeModules, { withFileTypes: true });
  } catch {
    return;
  }
  const now = Date.now();
  for (const entry of entries) {
    const fullPath = path.join(nodeModules, entry.name);
    if (entry.name.includes(".tombstone-")) {
      if (entry.name.startsWith(runPrefix) || entry.name.startsWith(seedPrefix)) {
        try {
          if (now - statSync(fullPath).mtimeMs > STALE_TOMBSTONE_MS) {
            rmSync(fullPath, { recursive: true, force: true });
          }
        } catch {
          // Ignore entries removed concurrently.
        }
      }
      continue;
    }
    if (entry.name.startsWith(runPrefix)) {
      if (entry.isDirectory()) pruneStaleRunDir(fullPath);
    } else if (entry.name.startsWith(seedPrefix) && !protectedSeedNames.has(entry.name)) {
      pruneStaleSeedEntry(fullPath, now);
    }
  }
}

function writeOwnerJsonAtomic(dir, owner) {
  const tmpPath = path.join(dir, `.owner.${owner.token}.tmp`);
  const ownerPath = path.join(dir, ".owner.json");
  writeFileSync(tmpPath, JSON.stringify(owner), "utf8");
  renameSync(tmpPath, ownerPath);
}

function removeOwnedRunDir(runDir, expectedToken) {
  try {
    const ownerPath = path.join(runDir, ".owner.json");
    if (existsSync(ownerPath)) {
      const owner = parseOwner(readFileSync(ownerPath, "utf8"));
      if (owner?.token && owner.token !== expectedToken) return;
    }
    const tombstone = makeTombstonePath(runDir);
    try {
      renameSync(runDir, tombstone);
      rmSync(tombstone, { recursive: true, force: true });
    } catch (error) {
      if (error?.code === "ENOENT") return;
      rmSync(runDir, { recursive: true, force: true });
    }
  } catch {
    // Ignore already-removed or busy cleanup on exit.
  }
}

function cloneSeedToRunDir(seedDir, runDir, runOwner) {
  const srcDeps = path.join(seedDir, "deps");
  const dstDeps = path.join(runDir, "deps");
  mkdirSync(dstDeps, { recursive: true });
  // Write ownership before populating deps so concurrent pruners immediately see a live owner.
  writeOwnerJsonAtomic(runDir, runOwner);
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
}

/**
 * Prepare an isolated Vite cacheDir for a single preview server (#2156).
 * Warms an immutable per-checkout-root seed cache once under a lock, then clones it via hardlinks (~2 ms).
 */
export async function preparePreviewCache(root, signal, { seedDir: customSeedDir, warmSeed } = {}) {
  const resolvedRoot = path.resolve(root);
  const seedDir = customSeedDir ? path.resolve(resolvedRoot, customSeedDir) : cacheSeedPath(resolvedRoot);
  if (!customSeedDir) pruneStaleEntries(resolvedRoot, seedDir);

  if (!isSeedReady(seedDir)) {
    const lockPath = `${seedDir}.lock`;
    await withSeedLock(lockPath, signal, async ({ verifyOwnership }) => {
      if (isSeedReady(seedDir)) return;
      const stagingDir = `${seedDir}.tmp-${process.pid}-${randomBytes(3).toString("hex")}`;
      try {
        if (warmSeed) await warmSeed(stagingDir);
        else await runWarmCache(resolvedRoot, stagingDir, signal);
        await commitStagingSeed(stagingDir, seedDir, verifyOwnership);
      } finally {
        rmSync(stagingDir, { recursive: true, force: true });
      }
    });
  }

  const tag = rootCacheTag(resolvedRoot);
  const runOwner = createOwnerRecord();
  const runDir = path.join(
    resolvedRoot,
    "node_modules",
    `.vite-test-run-${tag}-${process.pid}-${++runSeq}-${randomBytes(3).toString("hex")}`
  );
  activeRunDirs.set(runDir, runOwner.token);
  try {
    cloneSeedToRunDir(seedDir, runDir, runOwner);
  } catch (error) {
    activeRunDirs.delete(runDir);
    removeOwnedRunDir(runDir, runOwner.token);
    throw error;
  }
  return {
    dir: runDir,
    cleanup() {
      activeRunDirs.delete(runDir);
      removeOwnedRunDir(runDir, runOwner.token);
    },
  };
}
