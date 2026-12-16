import { spawn, spawnSync } from "node:child_process";
import {
  accessSync,
  chmodSync,
  constants as fsConstants,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  statSync,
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
export const daemonGoModPath = path.join(daemonSourceDir, "go.mod");

export function readRequiredGoVersion(goModPath = daemonGoModPath) {
  let content;
  try {
    content = readFileSync(goModPath, "utf8");
  } catch {
    return null;
  }
  const match = /^go\s+(\S+)/m.exec(content);
  return match ? match[1] : null;
}

const GO_PRERELEASE_RANK = { alpha: 1, beta: 2, rc: 3 };
const GO_VERSION_TUPLE_RE = /^(?:go)?(\d+)\.(\d+)(?:\.(\d+))?(?:-?(alpha|beta|rc)(\d+))?$/i;
const GO_VERSION_OUTPUT_RE = /\bgo((\d+)\.(\d+)(?:\.(\d+))?(?:-?(alpha|beta|rc)(\d+))?)(?=\s|$)/i;

function buildGoVersionTuple(major, minor, patch, prereleaseTag, prereleaseNum) {
  if (!prereleaseTag) {
    return [Number(major), Number(minor), Number(patch ?? 0), 1, 0, 0];
  }
  return [
    Number(major),
    Number(minor),
    Number(patch ?? 0),
    0,
    GO_PRERELEASE_RANK[prereleaseTag.toLowerCase()],
    Number(prereleaseNum),
  ];
}

export function parseGoVersionTuple(text) {
  const match = GO_VERSION_TUPLE_RE.exec(String(text ?? "").trim());
  if (!match) return null;
  return buildGoVersionTuple(match[1], match[2], match[3], match[4], match[5]);
}

export function parseGoVersionOutput(output) {
  const match = GO_VERSION_OUTPUT_RE.exec(String(output ?? ""));
  if (!match) return null;
  return {
    version: match[1],
    tuple: buildGoVersionTuple(match[2], match[3], match[4], match[5], match[6]),
  };
}

export function compareVersionTuples(left, right) {
  const length = Math.max(left.length, right.length);
  for (let i = 0; i < length; i += 1) {
    const diff = (left[i] ?? 0) - (right[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

function findEnvKey(env, targetLower) {
  return Object.keys(env).find((key) => key.toLowerCase() === targetLower);
}

function isUsableGoFile(filePath, platform = os.platform()) {
  try {
    if (!statSync(filePath).isFile()) return false;
    if (platform !== "win32") {
      accessSync(filePath, fsConstants.X_OK);
    }
    return true;
  } catch {
    return false;
  }
}

function findGoOnPath(env = process.env, platform = os.platform()) {
  const pathKey = findEnvKey(env, "path");
  const rawPath = pathKey ? env[pathKey] : "";
  if (!rawPath) return null;
  const delimiter = platform === "win32" ? ";" : ":";
  const entries = rawPath
    .split(delimiter)
    .map((entry) => entry.trim().replace(/^"(.*)"$/, "$1"))
    .filter(Boolean);
  let names = ["go"];
  if (platform === "win32") {
    const pathExtKey = findEnvKey(env, "pathext");
    const rawExt = (pathExtKey ? env[pathExtKey] : "") || ".EXE;.CMD;.BAT;.COM";
    const exts = rawExt
      .split(";")
      .map((ext) => ext.trim().toLowerCase())
      .filter(Boolean);
    names = [...new Set(["go.exe", ...exts.map((ext) => `go${ext}`)])];
  }
  for (const dir of entries) {
    for (const name of names) {
      const candidate = path.join(dir, name);
      if (isUsableGoFile(candidate, platform)) {
        return candidate;
      }
    }
  }
  return null;
}

export function pixiDevGoCandidates(root = repoRoot, platform = os.platform()) {
  const pixiEnv = path.join(root, ".pixi", "envs", "dev");
  if (platform === "win32") {
    return [
      path.join(pixiEnv, "Library", "bin", "go.exe"),
      path.join(pixiEnv, "bin", "go.exe"),
      path.join(pixiEnv, "go", "bin", "go.exe"),
    ];
  }
  return [path.join(pixiEnv, "bin", "go")];
}

function findPixiDevGoCandidates({ repoRoot: root = repoRoot, pixiGoPath = undefined, platform = os.platform() } = {}) {
  if (pixiGoPath === null) return [];
  let candidates;
  if (typeof pixiGoPath === "string") {
    candidates = [pixiGoPath];
  } else if (Array.isArray(pixiGoPath)) {
    candidates = pixiGoPath;
  } else {
    candidates = pixiDevGoCandidates(root, platform);
  }
  return candidates.filter((candidate) => isUsableGoFile(candidate, platform));
}

function envWithoutGoroot(env) {
  const copy = {};
  for (const [key, value] of Object.entries(env)) {
    if (key.toLowerCase() !== "goroot") {
      copy[key] = value;
    }
  }
  return copy;
}

function envForPixiGo(env, pixiGoBinary, platform = os.platform()) {
  const nextEnv = envWithoutGoroot(env);
  const binDir = path.dirname(pixiGoBinary);
  const pathKey = findEnvKey(nextEnv, "path") ?? "PATH";
  const delimiter = platform === "win32" ? ";" : ":";
  const existing = nextEnv[pathKey];
  nextEnv[pathKey] = existing ? `${binDir}${delimiter}${existing}` : binDir;
  return nextEnv;
}

function probeGoVersion(goBinary, env, { clearGoroot = false } = {}) {
  const probeEnv = clearGoroot ? envWithoutGoroot(env) : env;
  const result = spawnSync(goBinary, ["version"], {
    env: probeEnv,
    encoding: "utf8",
    timeout: 15_000,
    windowsHide: true,
  });
  if (result.error || result.status !== 0) {
    return null;
  }
  return parseGoVersionOutput(result.stdout);
}

function isSameFile(left, right) {
  try {
    return realpathSync(left) === realpathSync(right);
  } catch {
    return path.resolve(left) === path.resolve(right);
  }
}

/**
 * Resolve a usable `go` executable: checks `env.PATH` first and automatically
 * falls back to `<repoRoot>/.pixi/envs/dev` when Go is missing from `PATH` or
 * older than `daemon/go.mod`. When using Pixi's Go, removes any inherited
 * `GOROOT` and prepends the Pixi dev bin directory to `PATH`.
 */
export function resolveGoExecutable(
  env = process.env,
  {
    platform = os.platform(),
    repoRoot: root = repoRoot,
    pixiGoPath = undefined,
    goModPath = daemonGoModPath,
  } = {},
) {
  const requiredVersion = readRequiredGoVersion(goModPath);
  const requiredTuple = requiredVersion ? parseGoVersionTuple(requiredVersion) : null;
  const pathGo = findGoOnPath(env, platform);
  const pixiCandidates = findPixiDevGoCandidates({ repoRoot: root, pixiGoPath, platform });

  const candidates = [];
  if (pathGo) {
    candidates.push({
      command: pathGo,
      source: "path",
      env,
      clearGoroot: false,
    });
  }
  for (const pixiGo of pixiCandidates) {
    if (pathGo && isSameFile(pathGo, pixiGo)) {
      continue;
    }
    candidates.push({
      command: pixiGo,
      source: "pixi-dev",
      env: envForPixiGo(env, pixiGo, platform),
      clearGoroot: true,
    });
  }

  if (candidates.length === 0) {
    return null;
  }

  if (!requiredTuple) {
    const first = candidates[0];
    return {
      command: first.command,
      source: first.source,
      env: first.env,
      version: null,
      tooOld: false,
    };
  }

  let firstTooOld = null;
  for (const candidate of candidates) {
    const info = probeGoVersion(candidate.command, env, { clearGoroot: candidate.clearGoroot });
    if (!info) {
      continue;
    }
    if (compareVersionTuples(info.tuple, requiredTuple) >= 0) {
      return {
        command: candidate.command,
        source: candidate.source,
        env: candidate.env,
        version: info.version,
        tooOld: false,
      };
    }
    if (!firstTooOld) {
      firstTooOld = {
        command: candidate.command,
        source: candidate.source,
        env: candidate.env,
        version: info.version,
        tooOld: true,
      };
    }
  }

  return firstTooOld;
}

export function missingGoErrorMessage(
  goModPath = daemonGoModPath,
  reason = "Could not find 'go' on PATH or in .pixi/envs/dev",
) {
  const version = readRequiredGoVersion(goModPath);
  const requirement = version ? `Go ${version} or newer` : "Go";
  return (
    `${reason} to build wgsextractd (${requirement} is required). `
    + "Install the Pixi dev environment (`pixi install -e dev`), which is detected automatically "
    + "(or run via `pixi run -e dev ...`), "
    + "or install Go from https://go.dev/dl/ (or set WGSEXTRACTD_BIN to a prebuilt binary)."
  );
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
  {
    platform = os.platform(),
    arch = os.arch(),
    release = false,
    env = process.env,
    goCommand = undefined,
    goModPath = daemonGoModPath,
    repoRoot: root = repoRoot,
    pixiGoPath = undefined,
    hostPlatform = os.platform(),
  } = {},
) {
  const { goos, goarch } = goPlatformArch(platform, arch);
  let command = goCommand;
  let buildEnv = env;
  if (!command) {
    const resolved = resolveGoExecutable(env, {
      platform: hostPlatform,
      repoRoot: root,
      pixiGoPath,
      goModPath,
    });
    if (!resolved) {
      throw new Error(missingGoErrorMessage(goModPath));
    }
    if (resolved.tooOld) {
      const found = resolved.version ? `Go ${resolved.version}` : "The discovered Go";
      throw new Error(missingGoErrorMessage(goModPath, `${found} (${resolved.command}) is too old`));
    }
    command = resolved.command;
    buildEnv = resolved.env;
  }
  mkdirSync(path.dirname(outputPath), { recursive: true });
  const args = ["build"];
  if (release) {
    args.push("-trimpath", "-ldflags=-s -w");
  }
  args.push("-o", outputPath, "./cmd/wgsextractd");
  const result = spawnSync(command, args, {
    cwd: daemonSourceDir,
    stdio: "inherit",
    env: {
      ...buildEnv,
      CGO_ENABLED: "0",
      GOOS: goos,
      GOARCH: goarch,
    },
  });
  if (result.error) {
    const reason = result.error.code === "ENOENT"
      ? "Could not find 'go' on PATH or in .pixi/envs/dev"
      : `Could not launch 'go' (${result.error.message})`;
    throw new Error(missingGoErrorMessage(goModPath, reason));
  }
  if (result.status !== 0) {
    throw new Error(`go build ./cmd/wgsextractd failed with exit code ${result.status}`);
  }
  if (platform !== "win32") {
    chmodSync(outputPath, 0o755);
  }
  return outputPath;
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

/**
 * Locate or compile a usable host `wgsextractd` binary.
 * Honors `WGSEXTRACTD_BIN` when explicitly provided; otherwise builds into
 * `gui/app/dist/wgsextractd[.exe]` (rebuilding when any daemon/ source or
 * embedded asset is newer or missing, or when `forceRebuild` is true).
 */
export function ensureWgsextractd({ forceRebuild = false } = {}) {
  const override = process.env.WGSEXTRACTD_BIN?.trim();
  if (override) {
    const resolved = path.resolve(override);
    if (!existsSync(resolved)) {
      throw new Error(`WGSEXTRACTD_BIN does not exist: ${resolved}`);
    }
    return resolved;
  }

  const dest = path.join(appRoot, "dist", daemonBinaryName());
  if (!forceRebuild && existsSync(dest)) {
    const binMtime = statSync(dest).mtimeMs;
    if (binMtime >= newestMtimeMs(daemonSourceDir)) {
      return dest;
    }
  }
  return buildWgsextractd(dest);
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
