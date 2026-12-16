import { spawn, spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import {
  chmodSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeSync,
} from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
export const appRoot = path.resolve(scriptDir, "..");
export const guiRoot = path.resolve(appRoot, "..");
export const repoRoot = path.resolve(guiRoot, "..");
export const daemonSourceDir = path.join(repoRoot, "daemon");

const sleepBuffer = new Int32Array(new SharedArrayBuffer(4));
const DEFAULT_LOCK_TIMEOUT_MS = 300_000;
const DEFAULT_LOCK_POLL_MS = 50;
const DEFAULT_STALE_PARSE_GRACE_MS = 5_000;
const ensuredDaemons = new Map();

function sleepSync(ms) {
  if (ms <= 0) return;
  Atomics.wait(sleepBuffer, 0, 0, ms);
}

function isProcessAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

function replaceFileAtomic(
  tempPath,
  outputPath,
  { platform = os.platform(), maxAttempts = 20, retryDelayMs = 50 } = {},
) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      renameSync(tempPath, outputPath);
      return;
    } catch (error) {
      const retryable = platform === "win32"
        && (error?.code === "EPERM" || error?.code === "EACCES" || error?.code === "EBUSY");
      if (!retryable || attempt >= maxAttempts) {
        throw error;
      }
      sleepSync(retryDelayMs);
    }
  }
}

function readLockMetadata(lockPath) {
  try {
    const stat = statSync(lockPath);
    const raw = readFileSync(lockPath, "utf8");
    try {
      return { parsed: JSON.parse(raw), mtimeMs: stat.mtimeMs };
    } catch {
      return { parsed: null, mtimeMs: stat.mtimeMs };
    }
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    return { parsed: null, mtimeMs: Date.now() };
  }
}

function isLockStale(meta, now, { timeoutMs, staleParseGraceMs }) {
  if (!meta) return false;
  const { parsed, mtimeMs } = meta;
  if (parsed && Number.isInteger(parsed.pid) && parsed.pid > 0) {
    if (!isProcessAlive(parsed.pid)) {
      return true;
    }
    const createdAt = typeof parsed.createdAt === "number" ? parsed.createdAt : mtimeMs;
    return now - createdAt > timeoutMs;
  }
  return now - mtimeMs > staleParseGraceMs;
}

function withBuildLock(
  lockPath,
  fn,
  {
    timeoutMs = DEFAULT_LOCK_TIMEOUT_MS,
    pollMs = DEFAULT_LOCK_POLL_MS,
    staleParseGraceMs = DEFAULT_STALE_PARSE_GRACE_MS,
  } = {},
) {
  mkdirSync(path.dirname(lockPath), { recursive: true });
  const ownerToken = `${process.pid}-${Date.now()}-${randomBytes(6).toString("hex")}`;
  const payload = JSON.stringify({ pid: process.pid, createdAt: Date.now(), token: ownerToken });
  const deadline = Date.now() + timeoutMs;

  let acquired = false;
  while (!acquired) {
    try {
      const fd = openSync(lockPath, "wx");
      let wrote = false;
      try {
        writeSync(fd, payload);
        wrote = true;
      } finally {
        closeSync(fd);
        if (!wrote) {
          rmSync(lockPath, { force: true });
        }
      }
      acquired = true;
    } catch (error) {
      const retryableDeletePending = process.platform === "win32"
        && (error?.code === "EPERM" || error?.code === "EACCES");
      if (error?.code !== "EEXIST" && !retryableDeletePending) {
        throw error;
      }
      const now = Date.now();
      if (error?.code === "EEXIST") {
        const meta = readLockMetadata(lockPath);
        if (isLockStale(meta, now, { timeoutMs, staleParseGraceMs })) {
          rmSync(lockPath, { force: true });
          continue;
        }
        if (now >= deadline) {
          const holder = meta?.parsed?.pid ? ` (held by pid ${meta.parsed.pid})` : "";
          throw new Error(`Timed out waiting for wgsextractd build lock ${lockPath}${holder} after ${timeoutMs}ms.`);
        }
      } else if (now >= deadline) {
        throw error;
      }
      sleepSync(pollMs);
    }
  }

  try {
    return fn();
  } finally {
    try {
      const current = JSON.parse(readFileSync(lockPath, "utf8"));
      if (current?.token === ownerToken) {
        rmSync(lockPath, { force: true });
      }
    } catch {
      // Lock was already removed or replaced.
    }
  }
}

export function daemonBinaryName(platform = os.platform()) {
  return platform === "win32" ? "wgsextractd.exe" : "wgsextractd";
}

export function goPlatformArch(platform = os.platform(), arch = os.arch()) {
  const goos = { darwin: "darwin", linux: "linux", win32: "windows" }[platform];
  const goarch = { arm64: "arm64", x64: "amd64" }[arch];
  if (!goos || !goarch) {
    throw new Error(`Unsupported wgsextractd target platform: ${platform}-${arch}`);
  }
  return { goos, goarch };
}

export function buildWgsextractd(
  outputPath,
  { platform = os.platform(), arch = os.arch(), release = false, spawnSyncImpl = spawnSync } = {},
) {
  const { goos, goarch } = goPlatformArch(platform, arch);
  const dir = path.dirname(outputPath);
  mkdirSync(dir, { recursive: true });
  const tempPath = path.join(
    dir,
    `.${path.basename(outputPath)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`,
  );
  const args = ["build"];
  if (release) {
    args.push("-trimpath", "-ldflags=-s -w");
  }
  args.push("-o", tempPath, "./cmd/wgsextractd");
  try {
    const result = spawnSyncImpl("go", args, {
      cwd: daemonSourceDir,
      stdio: "inherit",
      env: {
        ...process.env,
        CGO_ENABLED: "0",
        GOOS: goos,
        GOARCH: goarch,
      },
    });
    if (result.error) {
      throw new Error(`Could not run 'go build ./cmd/wgsextractd': ${result.error.message}`);
    }
    if (result.status !== 0) {
      throw new Error(`go build ./cmd/wgsextractd failed with exit code ${result.status}`);
    }
    if (platform !== "win32") {
      chmodSync(tempPath, 0o755);
    }
    replaceFileAtomic(tempPath, outputPath, { platform });
    return outputPath;
  } finally {
    rmSync(tempPath, { force: true });
  }
}

function newestMtimeMs(dir) {
  let newest = 0;
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return 0;
  }
  for (const entry of entries) {
    if (entry.name === ".git" || entry.name === "out" || entry.name === "tmp") continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const sub = newestMtimeMs(full);
      if (sub > newest) newest = sub;
    } else if (entry.isFile()) {
      const mtime = statSync(full).mtimeMs;
      if (mtime > newest) newest = mtime;
    }
  }
  return newest;
}

function isFreshBinary(dest, sourceMtime) {
  if (!existsSync(dest)) return false;
  try {
    return statSync(dest).mtimeMs >= sourceMtime;
  } catch {
    return false;
  }
}

/**
 * Locate or compile a usable host `wgsextractd` binary.
 * Honors `WGSEXTRACTD_BIN` when explicitly provided; otherwise builds into
 * `gui/app/dist/wgsextractd[.exe]` (rebuilding when any daemon/ source or
 * embedded asset is newer or missing, or when `forceRebuild` is true).
 * Serializes cross-process builds via a lockfile next to the destination binary
 * and memoizes verified builds in-process so concurrent callers never race.
 */
export function ensureWgsextractd({
  forceRebuild = false,
  destPath,
  sourceDir = daemonSourceDir,
  buildImpl = buildWgsextractd,
  lockTimeoutMs = DEFAULT_LOCK_TIMEOUT_MS,
  lockPollMs = DEFAULT_LOCK_POLL_MS,
} = {}) {
  const override = destPath ? "" : process.env.WGSEXTRACTD_BIN?.trim();
  if (override) {
    const resolved = path.resolve(override);
    if (!existsSync(resolved)) {
      throw new Error(`WGSEXTRACTD_BIN does not exist: ${resolved}`);
    }
    return resolved;
  }

  const dest = destPath ? path.resolve(destPath) : path.join(appRoot, "dist", daemonBinaryName());
  const resolvedSourceDir = path.resolve(sourceDir);
  const cacheKey = `${dest}\0${resolvedSourceDir}`;
  const sourceMtime = newestMtimeMs(resolvedSourceDir);

  if (!forceRebuild) {
    const cached = ensuredDaemons.get(cacheKey);
    if (cached && cached.sourceMtime === sourceMtime && existsSync(dest)) {
      return dest;
    }
    if (isFreshBinary(dest, sourceMtime)) {
      ensuredDaemons.set(cacheKey, { sourceMtime });
      return dest;
    }
  }

  const lockPath = `${dest}.lock`;
  return withBuildLock(
    lockPath,
    () => {
      const lockedSourceMtime = newestMtimeMs(resolvedSourceDir);
      if (!forceRebuild && isFreshBinary(dest, lockedSourceMtime)) {
        ensuredDaemons.set(cacheKey, { sourceMtime: lockedSourceMtime });
        return dest;
      }
      const built = buildImpl(dest);
      ensuredDaemons.set(cacheKey, { sourceMtime: lockedSourceMtime });
      return built;
    },
    { timeoutMs: lockTimeoutMs, pollMs: lockPollMs },
  );
}

function hasAnyFlag(argv, names) {
  return argv.some((arg) => names.some((name) => arg === name || arg.startsWith(`${name}=`)));
}

/**
 * Resolve the default desktop app support directory matching
 * `runner.AppSupportDirectory()` in `daemon/internal/runner/platform.go`.
 */
export function defaultAppSupportDir(env = process.env, platform = os.platform()) {
  const rawName = (env.WGSEXTRACT_GUI_APP_DATA_NAME ?? "").trim() || "WGSExtract-gui-dev";
  const safeName = rawName.replace(/[^A-Za-z0-9_.-]/g, "-").replace(/^[.-]+|[.-]+$/g, "") || "bundle";
  if (platform === "darwin") {
    const home = env.HOME || os.homedir();
    return path.join(home, "Library", "Application Support", safeName);
  }
  if (platform === "win32") {
    const localAppData = env.LOCALAPPDATA || path.join(env.USERPROFILE || os.homedir(), "AppData", "Local");
    return path.join(localAppData, safeName);
  }
  const xdg = env.XDG_DATA_HOME || path.join(env.HOME || os.homedir(), ".local", "share");
  return path.join(xdg, safeName);
}

/**
 * Default desktop asset flags pointing `wgsextractd` at this checkout's built UI
 * directories when they exist on disk.
 */
export function defaultDesktopAssetArgs() {
  const args = [];
  for (const [flag, dir] of [
    ["--next-dir", path.join(appRoot, "dist", "next")],
    ["--classic-web-dir", path.join(appRoot, "web")],
    ["--classic-dist-dir", path.join(appRoot, "dist")],
    ["--resources-dir", path.join(guiRoot, "resources")],
  ]) {
    if (existsSync(dir)) {
      args.push(flag, dir);
    }
  }
  return args;
}

/**
 * Build default desktop `wgsextractd` serve arguments, supplying
 * `--app-support-dir` unless the caller already provided explicit storage flags
 * for both `--native-jobs` and `--native-library`.
 */
export function defaultDesktopDaemonArgs(argv = [], { env = process.env, platform = os.platform() } = {}) {
  const args = [
    "--native-jobs",
    "--native-library",
    "--viewer-files",
    "--allow-destructive",
    ...defaultDesktopAssetArgs(),
  ];
  const hasJobsStorage = hasAnyFlag(argv, ["--app-support-dir", "--workspace-dir", "--jobs-dir"]);
  const hasLibraryStorage = hasAnyFlag(argv, ["--app-support-dir", "--workspace-dir", "--library-registry"]);
  if (!hasJobsStorage || !hasLibraryStorage) {
    args.push("--app-support-dir", defaultAppSupportDir(env, platform));
  }
  return [...args, ...argv];
}

/**
 * Spawn `wgsextractd` on an ephemeral loopback port and wait for GFC_PORT_FILE.
 */
export async function startWgsextractd({
  binary = ensureWgsextractd(),
  args = [],
  env = process.env,
  cwd = guiRoot,
  apiToken = "",
  stdio = "inherit",
  timeoutMs = 30_000,
} = {}) {
  const portDir = await mkdtemp(path.join(os.tmpdir(), "wgsextractd-port-"));
  const portFile = path.join(portDir, "port");
  const childEnv = {
    ...env,
    GFC_PORT_FILE: portFile,
  };
  if (apiToken) {
    childEnv.GFC_API_TOKEN = apiToken;
  }
  const child = spawn(binary, args, {
    cwd,
    env: childEnv,
    stdio,
    windowsHide: true,
  });

  const close = async () => {
    try {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill("SIGTERM");
        await Promise.race([
          new Promise((resolve) => child.once("exit", resolve)),
          new Promise((resolve) => setTimeout(() => {
            if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
            resolve();
          }, 5_000)),
        ]);
      }
    } finally {
      await rm(portDir, { recursive: true, force: true }).catch(() => {});
    }
  };

  try {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (child.exitCode !== null || child.signalCode !== null) {
        throw new Error(`wgsextractd exited during startup (code=${child.exitCode}, signal=${child.signalCode}).`);
      }
      const raw = await readFile(portFile, "utf8").catch(() => "");
      const port = Number(raw.trim());
      if (Number.isInteger(port) && port > 0) {
        return { child, port, url: `http://127.0.0.1:${port}`, close };
      }
      await new Promise((resolve) => setTimeout(resolve, 25));
    }
    throw new Error(`Timed out waiting for wgsextractd to report its port within ${timeoutMs}ms.`);
  } catch (error) {
    await close();
    throw error;
  }
}
