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
  unlinkSync,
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
const DEFAULT_RELEASE_MAX_ATTEMPTS = 20;
const DEFAULT_RELEASE_RETRY_DELAY_MS = 25;
const MIN_PROBABLE_PID = 2;
const MAX_PROBABLE_PID = 0x7fffffff;
const TRANSIENT_FS_ERROR_CODES = new Set(["EPERM", "EACCES", "EBUSY"]);
const ensuredDaemons = new Map();

function sleepSync(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return;
  Atomics.wait(sleepBuffer, 0, 0, ms);
}

function isValidProbePid(pid) {
  return Number.isSafeInteger(pid) && pid >= MIN_PROBABLE_PID && pid <= MAX_PROBABLE_PID;
}

export function isConfirmedDeadPid(pid, { killImpl = (targetPid, signal) => process.kill(targetPid, signal) } = {}) {
  if (!isValidProbePid(pid)) return false;
  try {
    killImpl(pid, 0);
    return false;
  } catch (error) {
    return error?.code === "ESRCH";
  }
}

function validateLockOptions({ timeoutMs, pollMs }) {
  if (typeof timeoutMs !== "number" || !Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    throw new RangeError(`lockTimeoutMs must be a finite number > 0 (received ${String(timeoutMs)})`);
  }
  if (typeof pollMs !== "number" || !Number.isFinite(pollMs) || pollMs <= 0) {
    throw new RangeError(`lockPollMs must be a finite number > 0 (received ${String(pollMs)})`);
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
      const retryable = platform === "win32" && TRANSIENT_FS_ERROR_CODES.has(error?.code);
      if (!retryable || attempt >= maxAttempts) {
        throw error;
      }
      sleepSync(retryDelayMs);
    }
  }
}

function createLockPayload(ownerToken) {
  return JSON.stringify({ pid: process.pid, createdAt: Date.now(), token: ownerToken });
}

function isWindowsDeletePendingError(error, platform = process.platform) {
  return platform === "win32" && (error?.code === "EPERM" || error?.code === "EACCES");
}

function tryCreateLockFile(filePath, payload, { platform = process.platform } = {}) {
  try {
    const fd = openSync(filePath, "wx");
    let wrote = false;
    try {
      const buffer = Buffer.from(payload, "utf8");
      let offset = 0;
      while (offset < buffer.length) {
        offset += writeSync(fd, buffer, offset, buffer.length - offset);
      }
      wrote = true;
    } finally {
      closeSync(fd);
      if (!wrote) {
        try {
          unlinkSync(filePath);
        } catch {
          // Preserve the write/close error.
        }
      }
    }
    return { acquired: true, error: null };
  } catch (error) {
    if (error?.code === "EEXIST" || isWindowsDeletePendingError(error, platform)) {
      return { acquired: false, error };
    }
    throw error;
  }
}

function readLockOwner(lockPath) {
  let stat;
  let raw;
  try {
    stat = statSync(lockPath);
    raw = readFileSync(lockPath, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") {
      return { state: "missing" };
    }
    return { state: "unreadable", error };
  }
  try {
    const parsed = JSON.parse(raw);
    if (
      parsed
      && typeof parsed === "object"
      && typeof parsed.token === "string"
      && parsed.token.length > 0
      && isValidProbePid(parsed.pid)
    ) {
      return {
        state: "valid",
        pid: parsed.pid,
        token: parsed.token,
        createdAt: typeof parsed.createdAt === "number" ? parsed.createdAt : stat.mtimeMs,
        mtimeMs: stat.mtimeMs,
      };
    }
    return {
      state: "indeterminate",
      pid: parsed && typeof parsed === "object" ? parsed.pid : undefined,
      mtimeMs: stat.mtimeMs,
    };
  } catch {
    return { state: "indeterminate", mtimeMs: stat.mtimeMs };
  }
}

function isConfirmedStaleLock(owner, { killImpl } = {}) {
  return owner.state === "valid" && isConfirmedDeadPid(owner.pid, { killImpl });
}

function unlinkWithRetry(
  filePath,
  {
    maxAttempts = DEFAULT_RELEASE_MAX_ATTEMPTS,
    retryDelayMs = DEFAULT_RELEASE_RETRY_DELAY_MS,
    unlinkSyncImpl = unlinkSync,
  } = {},
) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      unlinkSyncImpl(filePath);
      return;
    } catch (error) {
      if (error?.code === "ENOENT") {
        return;
      }
      const retryable = TRANSIENT_FS_ERROR_CODES.has(error?.code);
      if (!retryable || attempt >= maxAttempts) {
        throw error;
      }
      sleepSync(retryDelayMs);
    }
  }
}

export function releaseOwnedLock(
  lockPath,
  ownerToken,
  {
    maxAttempts = DEFAULT_RELEASE_MAX_ATTEMPTS,
    retryDelayMs = DEFAULT_RELEASE_RETRY_DELAY_MS,
    readFileSyncImpl = readFileSync,
    unlinkSyncImpl = unlinkSync,
  } = {},
) {
  if (!Number.isSafeInteger(maxAttempts) || maxAttempts < 1) {
    throw new RangeError(`maxAttempts must be a safe integer >= 1 (received ${String(maxAttempts)})`);
  }
  for (let attempt = 1; ; attempt += 1) {
    let raw;
    try {
      raw = readFileSyncImpl(lockPath, "utf8");
    } catch (error) {
      if (error?.code === "ENOENT") {
        return;
      }
      const retryable = TRANSIENT_FS_ERROR_CODES.has(error?.code);
      if (!retryable || attempt >= maxAttempts) {
        throw new Error(
          `Failed to read wgsextractd build lock ${lockPath} before release: ${error.message}`,
          { cause: error },
        );
      }
      sleepSync(retryDelayMs);
      continue;
    }

    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (error) {
      throw new Error(
        `Failed to release wgsextractd build lock ${lockPath}: lock metadata is unreadable or corrupt (${error.message})`,
        { cause: error },
      );
    }
    if (
      !parsed
      || typeof parsed !== "object"
      || Array.isArray(parsed)
      || typeof parsed.token !== "string"
      || parsed.token.length === 0
    ) {
      throw new Error(
        `Failed to release wgsextractd build lock ${lockPath}: lock metadata is unreadable or corrupt (expected JSON object with token)`,
      );
    }
    if (parsed.token !== ownerToken) {
      return;
    }

    try {
      unlinkSyncImpl(lockPath);
      return;
    } catch (error) {
      if (error?.code === "ENOENT") {
        return;
      }
      const retryable = TRANSIENT_FS_ERROR_CODES.has(error?.code);
      if (!retryable || attempt >= maxAttempts) {
        throw new Error(
          `Failed to release wgsextractd build lock ${lockPath}: ${error.message}`,
          { cause: error },
        );
      }
      sleepSync(retryDelayMs);
    }
  }
}

function tryReclaimStaleLock(
  lockPath,
  reclaimLockPath,
  expectedDeadToken,
  ownerToken,
  ownerPayload,
  { platform = process.platform, killImpl, releaseOptions } = {},
) {
  const reclaimToken = `${process.pid}-${Date.now()}-${randomBytes(6).toString("hex")}`;
  const reclaimPayload = createLockPayload(reclaimToken);
  const reclaimAttempt = tryCreateLockFile(reclaimLockPath, reclaimPayload, { platform });

  if (!reclaimAttempt.acquired) {
    return false;
  }

  let acquiredMainLock = false;
  let bodyError;
  let bodyThrew = false;
  try {
    const current = readLockOwner(lockPath);
    if (current.state === "missing") {
      const direct = tryCreateLockFile(lockPath, ownerPayload, { platform });
      acquiredMainLock = direct.acquired;
    } else if (
      current.state === "valid"
      && current.token === expectedDeadToken
      && isConfirmedDeadPid(current.pid, { killImpl })
    ) {
      unlinkWithRetry(lockPath);
      const direct = tryCreateLockFile(lockPath, ownerPayload, { platform });
      acquiredMainLock = direct.acquired;
    }
  } catch (error) {
    bodyThrew = true;
    bodyError = error;
  }

  try {
    releaseOwnedLock(reclaimLockPath, reclaimToken, releaseOptions);
  } catch (releaseError) {
    if (acquiredMainLock) {
      try {
        releaseOwnedLock(lockPath, ownerToken, releaseOptions);
      } catch {
        // Preserve releaseError or bodyError.
      }
    }
    if (bodyThrew) {
      throw bodyError;
    }
    throw releaseError;
  }

  if (bodyThrew) {
    throw bodyError;
  }
  return acquiredMainLock;
}

function buildLockTimeoutError(lockPath, owner, timeoutMs, { reclaimLockPath, reclaimBlocked = false } = {}) {
  let detail = "";
  if (owner?.state === "valid") {
    detail = ` (held by pid ${owner.pid}${reclaimBlocked ? `; reclaim lock ${reclaimLockPath} is present` : ""})`;
  } else if (owner?.state === "indeterminate") {
    detail = owner.pid !== undefined
      ? ` (lock metadata has invalid/reserved pid ${String(owner.pid)})`
      : " (lock metadata is unreadable or corrupt)";
  } else if (owner?.state === "unreadable") {
    detail = " (lock file could not be read)";
  }
  return new Error(
    `Timed out waiting for wgsextractd build lock ${lockPath}${detail} after ${timeoutMs}ms.`,
  );
}

export function withBuildLock(
  lockPath,
  fn,
  {
    timeoutMs = DEFAULT_LOCK_TIMEOUT_MS,
    pollMs = DEFAULT_LOCK_POLL_MS,
    platform = process.platform,
    killImpl,
    releaseOptions,
  } = {},
) {
  validateLockOptions({ timeoutMs, pollMs });
  mkdirSync(path.dirname(lockPath), { recursive: true });
  const ownerToken = `${process.pid}-${Date.now()}-${randomBytes(6).toString("hex")}`;
  const payload = createLockPayload(ownerToken);
  const reclaimLockPath = `${lockPath}.reclaim`;
  const deadline = Date.now() + timeoutMs;

  let acquired = false;
  while (!acquired) {
    const attempt = tryCreateLockFile(lockPath, payload, { platform });
    if (attempt.acquired) {
      acquired = true;
      break;
    }

    let owner = null;
    let reclaimBlocked = false;
    if (attempt.error?.code === "EEXIST") {
      owner = readLockOwner(lockPath);
      if (owner.state === "missing" && Date.now() < deadline) {
        continue;
      }
      if (isConfirmedStaleLock(owner, { killImpl })) {
        const reclaimed = tryReclaimStaleLock(
          lockPath,
          reclaimLockPath,
          owner.token,
          ownerToken,
          payload,
          { platform, killImpl, releaseOptions },
        );
        if (reclaimed) {
          acquired = true;
          break;
        }
        reclaimBlocked = existsSync(reclaimLockPath);
      }
    }

    const remainingMs = deadline - Date.now();
    if (remainingMs <= 0) {
      if (attempt.error?.code === "EEXIST") {
        throw buildLockTimeoutError(lockPath, owner, timeoutMs, { reclaimLockPath, reclaimBlocked });
      }
      throw attempt.error;
    }
    sleepSync(Math.min(pollMs, remainingMs));
  }

  let result;
  let bodyError;
  let bodyThrew = false;
  try {
    result = fn();
  } catch (error) {
    bodyThrew = true;
    bodyError = error;
  }

  try {
    releaseOwnedLock(lockPath, ownerToken, releaseOptions);
  } catch (releaseError) {
    if (bodyThrew) {
      if (typeof bodyError === "object" && bodyError !== null) {
        try {
          if (!("lockReleaseError" in bodyError)) {
            bodyError.lockReleaseError = releaseError;
          }
        } catch {
          // Preserve frozen/non-extensible bodyError without masking it with TypeError.
        }
      }
      throw bodyError;
    }
    throw releaseError;
  }

  if (bodyThrew) {
    throw bodyError;
  }
  return result;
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

function readBinaryIdentity(filePath) {
  try {
    const stat = statSync(filePath);
    if (!stat.isFile()) return null;
    return {
      mtimeMs: stat.mtimeMs,
      size: stat.size,
      ino: stat.ino,
      dev: stat.dev,
    };
  } catch {
    return null;
  }
}

function sameBinaryIdentity(a, b) {
  if (!a || !b) return false;
  if (a.mtimeMs !== b.mtimeMs || a.size !== b.size) return false;
  if (a.ino && b.ino && a.ino !== b.ino) return false;
  if (a.dev && b.dev && a.dev !== b.dev) return false;
  return true;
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
  validateLockOptions({ timeoutMs: lockTimeoutMs, pollMs: lockPollMs });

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
    const currentIdentity = readBinaryIdentity(dest);
    const cached = ensuredDaemons.get(cacheKey);
    if (
      cached
      && cached.sourceMtime === sourceMtime
      && sameBinaryIdentity(currentIdentity, cached.binaryIdentity)
    ) {
      return dest;
    }
    if (currentIdentity && currentIdentity.mtimeMs >= sourceMtime) {
      ensuredDaemons.set(cacheKey, {
        sourceMtime,
        binaryIdentity: currentIdentity,
      });
      return dest;
    }
  }

  const lockPath = `${dest}.lock`;
  return withBuildLock(
    lockPath,
    () => {
      const lockedSourceMtime = newestMtimeMs(resolvedSourceDir);
      if (!forceRebuild) {
        const lockedIdentity = readBinaryIdentity(dest);
        if (lockedIdentity && lockedIdentity.mtimeMs >= lockedSourceMtime) {
          ensuredDaemons.set(cacheKey, {
            sourceMtime: lockedSourceMtime,
            binaryIdentity: lockedIdentity,
          });
          return dest;
        }
      }
      const built = buildImpl(dest);
      const builtIdentity = built === dest ? readBinaryIdentity(dest) : null;
      if (builtIdentity) {
        ensuredDaemons.set(cacheKey, {
          sourceMtime: lockedSourceMtime,
          binaryIdentity: builtIdentity,
        });
      } else {
        ensuredDaemons.delete(cacheKey);
      }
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
