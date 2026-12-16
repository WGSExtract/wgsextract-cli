import { spawn, spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync } from "node:fs";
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

export function missingGoErrorMessage(goModPath = daemonGoModPath, reason = "Could not find 'go' on PATH") {
  const version = readRequiredGoVersion(goModPath);
  const requirement = version ? `Go ${version} or newer` : "Go";
  return (
    `${reason} to build wgsextractd (${requirement} is required). `
    + "Install the Pixi dev environment (`pixi install -e dev`) and run via `pixi run -e dev ...`, "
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
    goCommand = "go",
    goModPath = daemonGoModPath,
  } = {},
) {
  const { goos, goarch } = goPlatformArch(platform, arch);
  mkdirSync(path.dirname(outputPath), { recursive: true });
  const args = ["build"];
  if (release) {
    args.push("-trimpath", "-ldflags=-s -w");
  }
  args.push("-o", outputPath, "./cmd/wgsextractd");
  const result = spawnSync(goCommand, args, {
    cwd: daemonSourceDir,
    stdio: "inherit",
    env: {
      ...env,
      CGO_ENABLED: "0",
      GOOS: goos,
      GOARCH: goarch,
    },
  });
  if (result.error) {
    const reason = result.error.code === "ENOENT"
      ? "Could not find 'go' on PATH"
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
