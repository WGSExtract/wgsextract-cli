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
const STALE_UNOWNED_AGE_MS = 24 * 60 * 60 * 1000;
const PUBLISH_BUSY_BUDGET_MS = 5_000;
const PUBLISH_INITIAL_DELAY_MS = 50;
const PUBLISH_MAX_DELAY_MS = 500;
const MAX_BROKEN_SEED_HEALS = 3;

const activeRunDirs = new Map();
const activeStagingDirs = new Map();
let runSeq = 0;
let pruned = false;

function cleanupActiveCachesOnExit() {
  for (const [dir, token] of activeRunDirs) {
    removeOwnedDir(dir, token);
  }
  activeRunDirs.clear();
  for (const [dir, token] of activeStagingDirs) {
    removeOwnedDir(dir, token);
  }
  activeStagingDirs.clear();
}

process.on("exit", cleanupActiveCachesOnExit);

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

function readPatchesStamp(patchesDir) {
  let names;
  try {
    names = readdirSync(patchesDir).sort();
  } catch {
    return [];
  }
  const entries = [];
  for (const name of names) {
    if (!name.endsWith(".patch")) continue;
    try {
      const stats = statSync(path.join(patchesDir, name));
      if (stats.isFile()) entries.push([name, stats.mtimeMs]);
    } catch {
      // Ignore files removed concurrently.
    }
  }
  return entries;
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
      installedLockfile: readOptional(path.join(resolvedRoot, "node_modules", ".package-lock.json")),
      patches: readPatchesStamp(path.join(resolvedRoot, "patches")),
      viteConfig: readOptional(path.join(resolvedRoot, "vite.config.js")),
      svelteConfig: readOptional(path.join(resolvedRoot, "svelte.config.js")),
    })
  ).slice(0, 16);
  return path.join(resolvedRoot, "node_modules", `.vite-test-seed-${tag}-${stamp}`);
}

export function hasSeedArtifacts(dir) {
  const metadataPath = path.join(dir, "deps", "_metadata.json");
  if (!existsSync(metadataPath) || !existsSync(path.join(dir, "_svelte_metadata.json"))) {
    return false;
  }
  let metadata;
  try {
    metadata = JSON.parse(readFileSync(metadataPath, "utf8"));
  } catch {
    return false;
  }
  if (!metadata || typeof metadata !== "object") return false;
  for (const section of [metadata.optimized, metadata.discovered, metadata.chunks]) {
    if (!section || typeof section !== "object") continue;
    for (const entry of Object.values(section)) {
      if (typeof entry?.file === "string" && !existsSync(path.join(dir, "deps", entry.file))) {
        return false;
      }
    }
  }
  return true;
}

export function isSeedReady(dir) {
  return existsSync(path.join(dir, SEED_READY_FILE)) && hasSeedArtifacts(dir);
}

function isWindowsBusy(error, platform = process.platform) {
  return platform === "win32" && ["EPERM", "EACCES", "EBUSY"].includes(error?.code ?? "");
}

function isPublishRaceError(error, platform = process.platform) {
  const code = error?.code ?? "";
  return code === "EEXIST" || code === "ENOTEMPTY" || code === "ENOTDIR" || isWindowsBusy(error, platform);
}

export function createOwnerRecord() {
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

const MAX_POSIX_PID = 0x7fffffff;

/**
 * Signal a POSIX process group only when pid is a strict integer in 2..0x7fffffff.
 * Throws RangeError on invalid values (undefined, null, NaN, <= 1, > 0x7fffffff,
 * non-integers) so broken spawns or mocks fail loudly instead of signalling 0 or -1 (#2711).
 */
export function safeKillProcessGroup(pid, signal = "SIGTERM") {
  if (!Number.isInteger(pid) || pid <= 1 || pid > MAX_POSIX_PID) {
    throw new RangeError(`Refusing to signal invalid POSIX process group id: ${String(pid)} (${typeof pid})`);
  }
  process.kill(-pid, signal);
}

const TASKKILL_TIMEOUT_MS = 5_000;

export function stopChildProcess(
  child,
  signal = "SIGTERM",
  { platform = process.platform, runSpawnSync = spawnSync } = {}
) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  if (!Number.isInteger(child.pid) || child.pid <= 1 || child.pid > MAX_POSIX_PID) {
    throw new RangeError(`Refusing to stop child process with invalid pid: ${String(child.pid)} (${typeof child.pid})`);
  }
  if (platform === "win32") {
    const result = runSpawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
      windowsHide: true,
      encoding: "utf8",
      timeout: TASKKILL_TIMEOUT_MS,
    });
    if (result.error) throw result.error;
    if (result.status !== 0 && result.status !== 128) {
      const detail = `${result.stdout ?? ""}${result.stderr ?? ""}`.trim();
      if (!/not found|no running instance/i.test(detail)) {
        throw new Error(`taskkill /PID ${child.pid} /T /F failed (status=${result.status}): ${detail}`);
      }
    }
    return;
  }
  try {
    safeKillProcessGroup(child.pid, signal);
  } catch (error) {
    if (error?.code === "ESRCH") return;
    // On macOS XNU, kill(-pgid, sig) returns EPERM when the process group is
    // already exiting/zombie; fall back to child.kill(signal) on darwin.
    if (platform === "darwin" && error?.code === "EPERM" && typeof child.kill === "function") {
      child.kill(signal);
      return;
    }
    throw error;
  }
}

async function runWarmCache(root, stagingDir, signal) {
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--warm-cache", "--cache-dir", stagingDir], {
    cwd: root,
    env: { ...process.env, WGSE_DEV_BUILD: "0" },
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
  const onAbort = () => stopChildProcess(child);
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    const [code, exitSignal] = await once(child, "exit");
    if (signal?.aborted) throw new Error("Preview cache warm aborted");
    if (code !== 0 || !hasSeedArtifacts(stagingDir)) {
      throw new Error(`Failed to warm Vite dependency cache (code=${code}, signal=${exitSignal}):\n${logs}`);
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    stopChildProcess(child, "SIGKILL");
  }
}

async function moveBrokenSeedAside(seedDir, { rename, isReady, wait, deadline, platform, signal }) {
  if (!existsSync(seedDir) || isReady(seedDir)) return false;
  const quarantineDir = `${seedDir}.tmp-${process.pid}-${randomBytes(6).toString("hex")}-broken`;
  try {
    rename(seedDir, quarantineDir);
  } catch (error) {
    if (error?.code === "ENOENT") return true;
    throw error;
  }
  // If another process published a valid seed just before our rename, put it back.
  if (isReady(quarantineDir)) {
    let delayMs = PUBLISH_INITIAL_DELAY_MS;
    while (true) {
      if (isReady(seedDir)) {
        tryRemoveEntry(quarantineDir);
        break;
      }
      try {
        rename(quarantineDir, seedDir);
        break;
      } catch (error) {
        // Preserve the valid quarantine unless another published seed is ready.
        if (isReady(seedDir)) {
          tryRemoveEntry(quarantineDir);
          break;
        }
        if (signal?.aborted) throw error;
        // Keep this good copy, but let the caller publish its own staging seed.
        if (!isWindowsBusy(error, platform) || Date.now() >= deadline) return false;
        await wait(Math.min(delayMs, Math.max(0, deadline - Date.now())));
        delayMs = Math.min(delayMs * 2, PUBLISH_MAX_DELAY_MS);
      }
    }
    return false;
  }
  tryRemoveEntry(quarantineDir);
  return true;
}

async function publishOrHealOnce(stagingDir, seedDir, { rename, isReady, platform, canHeal, wait, deadline, signal }) {
  if (isReady(seedDir)) return "done";
  if (canHeal && existsSync(seedDir)) {
    await moveBrokenSeedAside(seedDir, { rename, isReady, wait, deadline, platform, signal });
    return isReady(seedDir) ? "done" : "healed";
  }
  try {
    rename(stagingDir, seedDir);
    return "done";
  } catch (error) {
    if (isPublishRaceError(error, platform) && isReady(seedDir)) return "done";
    if (canHeal && isPublishRaceError(error, platform) && existsSync(seedDir)) return "retry-heal";
    throw error;
  }
}

export async function publishStagingSeed(
  stagingDir,
  seedDir,
  {
    rename = renameSync,
    wait = sleep,
    isReady = isSeedReady,
    platform = process.platform,
    budgetMs = PUBLISH_BUSY_BUDGET_MS,
    initialDelayMs = PUBLISH_INITIAL_DELAY_MS,
    maxDelayMs = PUBLISH_MAX_DELAY_MS,
    signal,
  } = {}
) {
  const deadline = Date.now() + budgetMs;
  let delayMs = initialDelayMs;
  let healAttempts = 0;

  while (true) {
    if (signal?.aborted) throw new Error("Preview cache publish aborted");
    const canHeal = healAttempts < MAX_BROKEN_SEED_HEALS;
    try {
      const status = await publishOrHealOnce(stagingDir, seedDir, {
        rename,
        isReady,
        platform,
        canHeal,
        wait,
        deadline,
        signal,
      });
      if (status === "done") return;
      if (status === "healed") healAttempts++;
    } catch (error) {
      if (!isWindowsBusy(error, platform) || Date.now() >= deadline) throw error;
      await wait(Math.min(delayMs, Math.max(0, deadline - Date.now())));
      delayMs = Math.min(delayMs * 2, maxDelayMs);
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
  if (!owner) return now - stats.mtimeMs > STALE_UNOWNED_AGE_MS;
  if (!isSameHostOwner(owner)) return false;
  if (owner.pid === process.pid) return false;
  if (owner.startedAt !== null && now - owner.startedAt <= staleAgeMs) return false;
  return !isPidAlive(owner.pid);
}

export function isPrunableStagingDir(dir, now, activeDirs = activeStagingDirs) {
  if (activeDirs.has(dir)) return false;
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
  return now - stats.mtimeMs > STALE_UNOWNED_AGE_MS;
}

function tryRemoveEntry(fullPath) {
  try {
    rmSync(fullPath, { recursive: true, force: true });
  } catch {
    // Ignore entries removed concurrently.
  }
}

export function isPrunablePublishedSeed(fullPath, now) {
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

export function writeOwnerJsonAtomic(dir, owner) {
  const tmpPath = path.join(dir, `.owner.${owner.token}.tmp`);
  const ownerPath = path.join(dir, ".owner.json");
  writeFileSync(tmpPath, JSON.stringify(owner), "utf8");
  renameSync(tmpPath, ownerPath);
}

export function removeOwnedDir(dir, expectedToken) {
  try {
    const owner = readDirOwner(dir);
    if (owner?.token && owner.token !== expectedToken) return;
    rmSync(dir, { recursive: true, force: true });
  } catch {
    // Ignore already-removed or busy cleanup on exit.
  }
}

export function cloneSeedToRunDir(seedDir, runDir, runOwner) {
  const srcDeps = path.join(seedDir, "deps");
  const dstDeps = path.join(runDir, "deps");
  mkdirSync(dstDeps, { recursive: true });
  // Write ownership before populating deps so concurrent pruners see a live owner immediately.
  writeOwnerJsonAtomic(runDir, runOwner);
  // Copy _svelte_metadata.json (never hardlink) because vite-plugin-svelte overwrites it in place on startup.
  copyFileSync(path.join(seedDir, "_svelte_metadata.json"), path.join(runDir, "_svelte_metadata.json"));
  let usedCopyFallback = false;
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
        usedCopyFallback = true;
      }
    }
  }
  return { usedCopyFallback };
}

async function ensureSeedReady(resolvedRoot, seedDir, signal, warmSeed) {
  if (isSeedReady(seedDir)) return;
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
    await publishStagingSeed(stagingDir, seedDir, { signal });
  } finally {
    activeStagingDirs.delete(stagingDir);
    removeOwnedDir(stagingDir, stagingOwner.token);
  }
}

/**
 * Prepare an isolated Vite cacheDir for a single preview server (#2156).
 * Warms an immutable content-addressed seed into a unique staging dir and publishes it via atomic rename,
 * then clones the published seed into a per-preview run dir via hardlinks (~2 ms).
 */
export async function preparePreviewCache(
  root,
  signal,
  { seedDir: customSeedDir, warmSeed, cloneSeed = cloneSeedToRunDir } = {}
) {
  if (signal?.aborted) throw new Error("Preview cache preparation aborted");
  const resolvedRoot = path.resolve(root);
  const tag = rootCacheTag(resolvedRoot);
  let lastError = null;

  for (let attempt = 0; attempt < 2; attempt++) {
    if (signal?.aborted) throw new Error("Preview cache preparation aborted");
    const seedDir = customSeedDir ? path.resolve(resolvedRoot, customSeedDir) : cacheSeedPath(resolvedRoot);
    if (!customSeedDir && attempt === 0) pruneStaleEntries(resolvedRoot, seedDir);

    await ensureSeedReady(resolvedRoot, seedDir, signal, warmSeed);

    const runOwner = createOwnerRecord();
    const runDir = path.join(
      resolvedRoot,
      "node_modules",
      `.vite-test-run-${tag}-${process.pid}-${++runSeq}-${randomBytes(3).toString("hex")}`
    );
    activeRunDirs.set(runDir, runOwner.token);
    try {
      const cloneResult = cloneSeed(seedDir, runDir, runOwner);
      if (!isSeedReady(seedDir) || !hasSeedArtifacts(runDir)) {
        throw new Error(`Cloned Vite cache from ${seedDir} into ${runDir} is incomplete`);
      }
      return {
        dir: runDir,
        usedCopyFallback: Boolean(cloneResult?.usedCopyFallback),
        cleanup() {
          activeRunDirs.delete(runDir);
          removeOwnedDir(runDir, runOwner.token);
        },
      };
    } catch (error) {
      activeRunDirs.delete(runDir);
      removeOwnedDir(runDir, runOwner.token);
      lastError = error;
    }
  }
  throw lastError;
}
