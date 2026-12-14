import { spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { once } from "node:events";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { publishStagingSeed, rootCacheTag, SEED_READY_FILE } from "./vite-cache.mjs";

const BUNDLE_VERSION = "v1";
const STALE_BUNDLE_AGE_MS = 300_000;
const activeStagingDirs = new Set();
const resolvedByRoot = new Map();
let pruned = false;

function cleanupBundleStagingOnExit() {
  for (const dir of activeStagingDirs) {
    try {
      rmSync(dir, { recursive: true, force: true });
    } catch {
      // Ignore concurrent cleanup.
    }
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

function pruneStaleBundleDirs(resolvedRoot, currentBundleDir) {
  if (pruned) return;
  pruned = true;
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
    if (activeStagingDirs.has(fullPath)) continue;
    try {
      if (now - statSync(fullPath).mtimeMs > STALE_BUNDLE_AGE_MS) {
        rmSync(fullPath, { recursive: true, force: true });
      }
    } catch {
      // Ignore concurrent cleanup.
    }
  }
}

async function runBundleBuild(root, stagingDir, signal) {
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--build-test-bundle", "--bundle-dir", stagingDir], {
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
    if (signal?.aborted) throw new Error("Preview bundle build aborted");
    if (code !== 0 || !existsSync(path.join(stagingDir, "index.html"))) {
      throw new Error(`Failed to build preview test bundle (code=${code}, signal=${exitSignal}):\n${logs}`);
    }
  } finally {
    signal?.removeEventListener("abort", onAbort);
    stopChild(child, "SIGKILL");
  }
}

/**
 * Prepare a content-addressed prebuilt preview bundle for browser tests (#2297).
 * Built once per source stamp and shared read-only across all browser test files.
 */
export async function preparePreviewBundle(root, signal) {
  if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
  const resolvedRoot = path.resolve(root);
  const cached = resolvedByRoot.get(resolvedRoot);
  if (cached && isPreviewBundleReady(cached)) return cached;

  const bundleDir = previewBundlePath(resolvedRoot);
  pruneStaleBundleDirs(resolvedRoot, bundleDir);
  if (isPreviewBundleReady(bundleDir)) {
    resolvedByRoot.set(resolvedRoot, bundleDir);
    return bundleDir;
  }

  const stagingDir = `${bundleDir}.tmp-${process.pid}-${randomBytes(6).toString("hex")}`;
  activeStagingDirs.add(stagingDir);
  try {
    mkdirSync(stagingDir, { recursive: true });
    await runBundleBuild(resolvedRoot, stagingDir, signal);
    if (signal?.aborted) throw new Error("Preview bundle preparation aborted");
    writeFileSync(
      path.join(stagingDir, SEED_READY_FILE),
      JSON.stringify({ version: BUNDLE_VERSION, pid: process.pid, readyAt: Date.now() }),
      "utf8"
    );
    await publishStagingSeed(stagingDir, bundleDir, { isReady: isPreviewBundleReady, signal });
    resolvedByRoot.set(resolvedRoot, bundleDir);
    return bundleDir;
  } finally {
    activeStagingDirs.delete(stagingDir);
    try {
      rmSync(stagingDir, { recursive: true, force: true });
    } catch {
      // Ignore already moved or removed staging dir.
    }
  }
}
