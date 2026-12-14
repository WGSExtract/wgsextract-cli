import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import {
  createOwnerRecord,
  isPrunablePublishedSeed,
  isPrunableStagingDir,
  publishStagingSeed,
  removeOwnedDir,
  rootCacheTag,
  SEED_READY_FILE,
  writeOwnerJsonAtomic,
} from "./vite-cache.mjs";

const BUNDLE_VERSION = "v1";
const BUILD_ABORT_KILL_MS = 5_000;
const activeStagingDirs = new Map();
const readyBundles = new Set();
const inflightBuilds = new Map();
let pruned = false;

function cleanupBundleStagingOnExit() {
  for (const [dir, token] of activeStagingDirs) {
    removeOwnedDir(dir, token);
  }
  activeStagingDirs.clear();
}

process.on("exit", cleanupBundleStagingOnExit);

function hashFile(hash, label, filePath) {
  hash.update(`F:${label}\0`);
  try {
    hash.update(readFileSync(filePath));
  } catch {
    hash.update("<missing>");
  }
  hash.update("\0");
}

function hashDirectory(hash, baseLabel, dirPath) {
  let entries;
  try {
    entries = readdirSync(dirPath, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
  } catch {
    return;
  }
  for (const entry of entries) {
    if (entry.name.startsWith(".") || entry.name === "node_modules" || entry.name === "dist" || entry.name === "out") {
      continue;
    }
    const fullPath = path.join(dirPath, entry.name);
    const label = `${baseLabel}/${entry.name}`;
    if (entry.isDirectory()) {
      hashDirectory(hash, label, fullPath);
    } else if (entry.isFile()) {
      hashFile(hash, label, fullPath);
    }
  }
}

export function previewBundlePath(root) {
  const resolvedRoot = path.resolve(root);
  const tag = rootCacheTag(resolvedRoot);
  const hash = createHash("sha256");
  hash.update(`preview-bundle:${BUNDLE_VERSION}:${resolvedRoot}\0`);
  for (const rel of [
    "index.html",
    "vite.config.js",
    "svelte.config.js",
    "tsconfig.json",
    "package.json",
    "package-lock.json",
    "node_modules/.package-lock.json",
    "scripts/locale-catalogues.mjs",
    "scripts/dev.mjs",
  ]) {
    hashFile(hash, rel, path.join(resolvedRoot, rel));
  }
  for (const locale of ["en", "de", "fr", "pt-BR"]) {
    const rel = `../resources/BuiltinStrings/strings.${locale}.toml`;
    hashFile(hash, rel, path.resolve(resolvedRoot, rel));
  }
  hashDirectory(hash, "src", path.join(resolvedRoot, "src"));
  hashDirectory(hash, "public", path.join(resolvedRoot, "public"));
  hashDirectory(hash, "patches", path.join(resolvedRoot, "patches"));
  hashDirectory(hash, "app/shared", path.resolve(resolvedRoot, "../app/shared"));
  hashDirectory(hash, "app/web/src/client", path.resolve(resolvedRoot, "../app/web/src/client"));
  const stamp = hash.digest("hex").slice(0, 16);
  return path.join(resolvedRoot, "node_modules", `.vite-test-bundle-${tag}-${stamp}`);
}

export function isPreviewBundleReady(dir) {
  return (
    existsSync(path.join(dir, SEED_READY_FILE)) &&
    existsSync(path.join(dir, "index.html")) &&
    existsSync(path.join(dir, "assets"))
  );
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

export function pruneStaleBundleDirs(root, currentBundleDir, { force = false } = {}) {
  if (pruned && !force) return;
  pruned = true;
  const resolvedRoot = path.resolve(root);
  const nodeModules = path.join(resolvedRoot, "node_modules");
  const prefix = `.vite-test-bundle-${rootCacheTag(resolvedRoot)}-`;
  const currentName = path.basename(currentBundleDir);
  const now = Date.now();
  let entries;
  try {
    entries = readdirSync(nodeModules, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    if (!entry.isDirectory() || !entry.name.startsWith(prefix) || entry.name === currentName) continue;
    const fullPath = path.join(nodeModules, entry.name);
    const prunable = entry.name.includes(".tmp-")
      ? isPrunableStagingDir(fullPath, now, activeStagingDirs)
      : isPrunablePublishedSeed(fullPath, now);
    if (!prunable) continue;
    try {
      rmSync(fullPath, { recursive: true, force: true });
    } catch {
      // Ignore concurrent cleanup.
    }
  }
}

async function runBundleBuild(root, outDir, signal) {
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--build-test-bundle", "--bundle-dir", outDir], {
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
  let killTimer;
  const onAbort = () => {
    stopChild(child, "SIGTERM");
    if (!killTimer) {
      killTimer = setTimeout(() => stopChild(child, "SIGKILL"), BUILD_ABORT_KILL_MS);
      killTimer.unref?.();
    }
  };
  signal?.addEventListener("abort", onAbort, { once: true });
  if (signal?.aborted) onAbort();
  try {
    const [code, exitSignal] = await once(child, "exit");
    if (signal?.aborted) throw new Error("Preview bundle build aborted");
    if (code !== 0 || !existsSync(path.join(outDir, "index.html"))) {
      throw new Error(`Failed to build preview test bundle (code=${code}, signal=${exitSignal}):\n${logs}`);
    }
  } finally {
    clearTimeout(killTimer);
    signal?.removeEventListener("abort", onAbort);
    stopChild(child, "SIGKILL");
  }
}

async function awaitWithAbort(promise, signal) {
  if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
  if (!signal) return promise;
  let onAbort;
  try {
    return await Promise.race([
      promise,
      new Promise((_resolve, reject) => {
        onAbort = () => reject(new Error("Preview bundle preparation aborted"));
        signal.addEventListener("abort", onAbort, { once: true });
      }),
    ]);
  } finally {
    if (onAbort) signal.removeEventListener("abort", onAbort);
  }
}

/**
 * Prepare a content-addressed prebuilt preview bundle for browser tests (#2297).
 * Built once per source stamp and shared read-only across all browser test files.
 */
export async function preparePreviewBundle(root, signal, { buildBundle = runBundleBuild } = {}) {
  if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
  const resolvedRoot = path.resolve(root);
  const bundleDir = previewBundlePath(resolvedRoot);
  if (readyBundles.has(bundleDir) && isPreviewBundleReady(bundleDir)) return bundleDir;

  pruneStaleBundleDirs(resolvedRoot, bundleDir);

  while (true) {
    if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
    if (isPreviewBundleReady(bundleDir)) {
      readyBundles.add(bundleDir);
      return bundleDir;
    }
    const existingBuild = inflightBuilds.get(bundleDir);
    if (!existingBuild) break;
    await awaitWithAbort(
      existingBuild.catch(() => undefined),
      signal
    );
  }

  const stagingOwner = createOwnerRecord();
  const stagingDir = `${bundleDir}.tmp-${process.pid}-${stagingOwner.token.slice(0, 12)}`;
  const buildOutDir = path.join(stagingDir, "bundle");
  activeStagingDirs.set(stagingDir, stagingOwner.token);

  const buildPromise = (async () => {
    try {
      mkdirSync(stagingDir, { recursive: true });
      writeOwnerJsonAtomic(stagingDir, stagingOwner);
      await buildBundle(resolvedRoot, buildOutDir, signal);
      if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
      writeFileSync(
        path.join(buildOutDir, SEED_READY_FILE),
        JSON.stringify({ version: BUNDLE_VERSION, pid: process.pid, readyAt: Date.now() }),
        "utf8"
      );
      await publishStagingSeed(buildOutDir, bundleDir, { isReady: isPreviewBundleReady, signal });
      readyBundles.add(bundleDir);
      return bundleDir;
    } finally {
      activeStagingDirs.delete(stagingDir);
      removeOwnedDir(stagingDir, stagingOwner.token);
    }
  })();

  inflightBuilds.set(bundleDir, buildPromise);
  try {
    return await buildPromise;
  } finally {
    if (inflightBuilds.get(bundleDir) === buildPromise) inflightBuilds.delete(bundleDir);
  }
}
