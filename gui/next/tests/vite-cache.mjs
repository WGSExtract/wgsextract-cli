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

const SEED_VERSION = "v2";
export const SEED_READY_FILE = ".ready";
const STALE_RUN_AGE_MS = 60_000;
const STALE_SEED_AGE_MS = 300_000;
const STALE_UNOWNED_STAGING_AGE_MS = 24 * 60 * 60 * 1000;

const activeRunDirs = new Map();
const activeStagingDirs = new Map();
let runSeq = 0;
let pruned = false;

process.on("exit", () => {
  for (const [dir, token] of activeRunDirs) {
    removeOwnedDir(dir, token);
  }
  activeRunDirs.clear();
  for (const [dir, token] of activeStagingDirs) {
    removeOwnedDir(dir, token);
  }
  activeStagingDirs.clear();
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

export function hasSeedArtifacts(dir) {
  return existsSync(path.join(dir, "deps", "_metadata.json")) && existsSync(path.join(dir, "_svelte_metadata.json"));
}

export function isSeedReady(dir) {
  return existsSync(path.join(dir, SEED_READY_FILE)) && hasSeedArtifacts(dir);
}

function isWindowsBusy(error) {
  return process.platform === "win32" && ["EPERM", "EACCES", "EBUSY"].includes(error?.code ?? "");
}

function isPublishRaceError(error) {
  const code = error?.code ?? "";
  return code === "EEXIST" || code === "ENOTEMPTY" || isWindowsBusy(error);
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
    if (
      typeof parsed.hostname !== "string" ||
      parsed.hostname.length === 0 ||
      !Number.isInteger(parsed.pid) ||
      parsed.pid <= 0
    ) {
      return null;
    }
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

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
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
    if (code !== 0 || !hasSeedArtifacts(stagingDir)) {
      throw new Error(`Failed to warm Vite dependency cache (code=${code}, signal=${exitSignal}):\n${logs}`);
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    stopChild(child, "SIGKILL");
  }
}

async function publishStagingSeed(stagingDir, seedDir) {
  for (let attempt = 0; attempt < 5; attempt++) {
    if (isSeedReady(seedDir)) return;
    try {
      renameSync(stagingDir, seedDir);
      return;
    } catch (error) {
      if (isPublishRaceError(error) && isSeedReady(seedDir)) return;
      if (attempt === 4 || !isWindowsBusy(error)) throw error;
      await sleep(50);
    }
  }
}

function isSameHostOwner(owner) {
  return owner.hostname.toLowerCase() === hostname().toLowerCase();
}

function isStagingSeedName(name) {
  return name.includes(".tmp-");
}

function isProvablyDeadRunDir(dir, now, staleAgeMs) {
  if (activeRunDirs.has(dir)) return false;
  let stats;
  try {
    stats = statSync(dir);
  } catch {
    return false;
  }
  if (!stats.isDirectory()) return false;
  if (now - stats.mtimeMs <= staleAgeMs) return false;
  const owner = readDirOwner(dir);
  if (!owner) return false;
  if (!isSameHostOwner(owner)) return false;
  if (owner.pid === process.pid) return false;
  if (owner.startedAt !== null && now - owner.startedAt <= staleAgeMs) return false;
  return !isPidAlive(owner.pid);
}

function isPrunableStagingDir(dir, now) {
  if (activeStagingDirs.has(dir)) return false;
  let stats;
  try {
    stats = statSync(dir);
  } catch {
    return false;
  }
  if (!stats.isDirectory()) return false;
  const owner = readDirOwner(dir);
  if (owner) {
    if (!isSameHostOwner(owner)) return false;
    if (owner.pid === process.pid) return false;
    return !isPidAlive(owner.pid);
  }
  return now - stats.mtimeMs > STALE_UNOWNED_STAGING_AGE_MS;
}

function tryRemoveEntry(fullPath) {
  try {
    rmSync(fullPath, { recursive: true, force: true });
  } catch {
    // Ignore entries removed concurrently.
  }
}

function isPrunablePublishedSeed(fullPath, now) {
  try {
    return now - statSync(fullPath).mtimeMs > STALE_SEED_AGE_MS;
  } catch {
    return false;
  }
}

function shouldPruneEntry(entry, fullPath, { runPrefix, seedPrefix, currentSeedName, now }) {
  if (entry.name.startsWith(runPrefix)) {
    return entry.isDirectory() && isProvablyDeadRunDir(fullPath, now, STALE_RUN_AGE_MS);
  }
  if (!entry.name.startsWith(seedPrefix) || entry.name === currentSeedName) return false;
  if (isStagingSeedName(entry.name)) {
    return entry.isDirectory() && isPrunableStagingDir(fullPath, now);
  }
  return isPrunablePublishedSeed(fullPath, now);
}

export function pruneStaleEntries(root, currentSeedDir, { force = false } = {}) {
  if (pruned && !force) return;
  pruned = true;
  const nodeModules = path.join(path.resolve(root), "node_modules");
  const tag = rootCacheTag(root);
  const matcher = {
    runPrefix: `.vite-test-run-${tag}-`,
    seedPrefix: `.vite-test-seed-${tag}-`,
    currentSeedName: path.basename(currentSeedDir),
    now: Date.now(),
  };
  let entries;
  try {
    entries = readdirSync(nodeModules, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    const fullPath = path.join(nodeModules, entry.name);
    if (shouldPruneEntry(entry, fullPath, matcher)) tryRemoveEntry(fullPath);
  }
}

function writeOwnerJsonAtomic(dir, owner) {
  const tmpPath = path.join(dir, `.owner.${owner.token}.tmp`);
  const ownerPath = path.join(dir, ".owner.json");
  writeFileSync(tmpPath, JSON.stringify(owner), "utf8");
  renameSync(tmpPath, ownerPath);
}

function removeOwnedDir(dir, expectedToken) {
  try {
    const owner = readDirOwner(dir);
    if (owner?.token && owner.token !== expectedToken) return;
    rmSync(dir, { recursive: true, force: true });
  } catch {
    // Ignore already-removed or busy cleanup on exit.
  }
}

function cloneSeedToRunDir(seedDir, runDir, runOwner) {
  const srcDeps = path.join(seedDir, "deps");
  const dstDeps = path.join(runDir, "deps");
  mkdirSync(dstDeps, { recursive: true });
  // Write ownership before populating deps so concurrent pruners see a live owner immediately.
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
 * Warms an immutable content-addressed seed into a unique staging dir and publishes it via atomic rename,
 * then clones the published seed into a per-preview run dir via hardlinks (~2 ms).
 */
export async function preparePreviewCache(root, signal, { seedDir: customSeedDir, warmSeed } = {}) {
  if (signal?.aborted) throw new Error("Preview cache preparation aborted");
  const resolvedRoot = path.resolve(root);
  const seedDir = customSeedDir ? path.resolve(resolvedRoot, customSeedDir) : cacheSeedPath(resolvedRoot);
  if (!customSeedDir) pruneStaleEntries(resolvedRoot, seedDir);

  if (!isSeedReady(seedDir)) {
    const stagingOwner = createOwnerRecord();
    const stagingDir = `${seedDir}.tmp-${process.pid}-${stagingOwner.token.slice(0, 12)}`;
    activeStagingDirs.set(stagingDir, stagingOwner.token);
    try {
      mkdirSync(stagingDir, { recursive: true });
      // Write ownership at creation so concurrent pruners only remove provably dead staging dirs.
      writeOwnerJsonAtomic(stagingDir, stagingOwner);
      if (warmSeed) await warmSeed(stagingDir);
      else await runWarmCache(resolvedRoot, stagingDir, signal);
      if (signal?.aborted) throw new Error("Preview cache preparation aborted");
      if (!hasSeedArtifacts(stagingDir)) {
        throw new Error(`Warmup did not produce Vite cache artifacts in ${stagingDir}`);
      }
      writeFileSync(
        path.join(stagingDir, SEED_READY_FILE),
        JSON.stringify({ version: SEED_VERSION, pid: process.pid, readyAt: Date.now() }),
        "utf8"
      );
      await publishStagingSeed(stagingDir, seedDir);
    } finally {
      activeStagingDirs.delete(stagingDir);
      removeOwnedDir(stagingDir, stagingOwner.token);
    }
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
    removeOwnedDir(runDir, runOwner.token);
    throw error;
  }
  return {
    dir: runDir,
    cleanup() {
      activeRunDirs.delete(runDir);
      removeOwnedDir(runDir, runOwner.token);
    },
  };
}
