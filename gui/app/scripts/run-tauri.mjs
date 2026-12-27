#!/usr/bin/env node
import { existsSync } from "node:fs";
import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawn, execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { parse as parseToml } from "smol-toml";
import { loadBundleMetadata } from "./bundle-metadata.mjs";
import {
  resolveExplicitTauriTarget,
  resolveTauriDaemonTarget,
  withTauriTargetArg,
} from "./prepare-tauri-daemon.mjs";
import { loadAwareCount, testResources as developmentResources } from "./test-workers.mjs";
import { watchStyles } from "./web-styles.mjs";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const execFileAsync = promisify(execFile);
const prepareDaemonPath = path.join(scriptDir, "prepare-tauri-daemon.mjs");

const webuiRoot = path.resolve(scriptDir, "..");
const repoRoot = path.resolve(webuiRoot, "..");
const devConfigPath = path.join(repoRoot, ".devconfig.toml");
const tauriDir = path.join(webuiRoot, "web", "packagers", "tauri");
const tauriScript = path.join(
  webuiRoot,
  "node_modules",
  "@tauri-apps",
  "cli",
  "tauri.js"
);
const generatedConfigPath = path.join(repoRoot, "tmp", "tauri.conf.generated.json");
const generatedBundlePath = path.join(tauriDir, "resources", "EmbeddedBundle");
const generatedBrandingPath = path.join(tauriDir, "resources", "branding.json");
const tauriReleaseBundlePath = path.join(tauriDir, "target", "release", "bundle");
const NO_SUFFIX_SENTINEL = "none";
const distributionSuffixes = [
  "Linux AppImage WebUI",
  "macOS WebUI",
  "Windows WebUI",
  "Ubuntu WebUI",
  "Fedora WebUI",
  "Linux WebUI",
  "Arch WebUI",
  "macOS",
  "WebUI",
];
const devConfig = await loadDevConfig();

if (isMainModule()) {
  await main();
}

export async function main(
  argv = process.argv.slice(2),
  platform = os.platform(),
  {
    arch = os.arch(),
    env = process.env,
    rustHostTriple,
    runCommand = run,
    prepareBranding: prepareBrandingHook = prepareBranding,
    cleanupBranding: cleanupBrandingHook = cleanupGeneratedFiles,
    load = {},
  } = {},
) {
  if (argv.length === 0) {
    throw new Error("Usage: node scripts/run-tauri.mjs <tauri args...>");
  }

  const appArgs = argv.indexOf("--");
  let tauriArgs = appArgs === -1 ? [...argv] : argv.slice(0, appArgs);
  const launchArgs = appArgs === -1 ? [] : argv.slice(appArgs);
  const buildsApp = tauriArgs[0] === "build" || tauriArgs[0] === "dev";
  let explicitTarget = null;

  if (buildsApp) {
    const targetOptions = { platform, arch, env };
    if (rustHostTriple !== undefined) {
      targetOptions.rustHostTriple = rustHostTriple;
    }
    const resolvedTarget = resolveTauriDaemonTarget(tauriArgs, targetOptions);
    explicitTarget = resolveExplicitTauriTarget(tauriArgs, env);
    if (explicitTarget) {
      tauriArgs = withTauriTargetArg(tauriArgs, explicitTarget.targetTriple);
    }
    if (env.TAURI_DAEMON_PREPARED_TARGET !== resolvedTarget.targetTriple) {
      await runCommand(
        process.execPath,
        [prepareDaemonPath, "--target", resolvedTarget.targetTriple],
        { cwd: webuiRoot, env },
      );
    }
  }

  await prepareBrandingHook({
    development: isDevelopmentBuild(tauriArgs),
    targetTriple: explicitTarget?.targetTriple ?? null,
    env,
  });
  let styles;
  try {
    if (tauriArgs[0] === "dev") styles = watchStyles();
    const childEnv = buildsApp ? await cargoBuildEnv(env, platform, load) : env;
    await runCommand(process.execPath, [tauriScript, ...tauriArgs, "-c", generatedConfigPath, ...launchArgs], {
      cwd: tauriDir,
      env: tauriChildEnv(childEnv, platform),
    });
  } finally {
    styles?.close();
    await cleanupBrandingHook();
  }
}

async function prepareBranding({ development = false, targetTriple = null, env = process.env } = {}) {
  const baseConfigPath = path.join(tauriDir, "tauri.conf.json");
  const baseConfig = JSON.parse(await readFile(baseConfigPath, "utf8"));
  const bundlePath = resolveEmbeddedBundlePath();
  const bundleMetadata = await loadBundleMetadata(bundlePath);
  const appName = tauriProductName(
    resolveAppName(bundlePath, baseConfig.productName),
    env.TAURI_PRODUCT_SUFFIX,
  );
  const appVersion = resolveAppVersion(bundleMetadata, baseConfig.version);
  const appIdentifier = devAppIdentifier(resolveAppIdentifier(baseConfig.identifier), development);

  await mkdir(path.dirname(generatedConfigPath), { recursive: true });
  await rm(generatedBundlePath, { recursive: true, force: true });
  await rm(generatedBrandingPath, { force: true });
  if (env.TAURI_CLEAN_RELEASE_BUNDLE !== "0") {
    await rm(tauriReleaseBundlePath, { recursive: true, force: true });
    if (targetTriple) {
      await rm(path.join(tauriDir, "target", targetTriple, "release", "bundle"), {
        recursive: true,
        force: true,
      });
    }
  }

  const copied = await copyGitFiltered(bundlePath, generatedBundlePath, repoRoot);
  if (!copied) {
    await cp(bundlePath, generatedBundlePath, { recursive: true });
  }
  await writeFile(
    generatedBrandingPath,
    `${JSON.stringify(
      {
        appName,
        appVersion,
        appIdentifier,
        embeddedBundlePath: path.relative(repoRoot, bundlePath),
        embeddedBundleResourcePath: "examples/EmbeddedBundle",
      },
      null,
      2
    )}\n`,
    "utf8"
  );

  const generatedConfig = {
    ...baseConfig,
    productName: appName,
    version: appVersion,
    identifier: appIdentifier,
  };
  configureUpdater(generatedConfig);
  configureMacOSSigning(generatedConfig);
  await writeFile(generatedConfigPath, `${JSON.stringify(generatedConfig, null, 2)}\n`, "utf8");
  return { appName, appVersion, bundlePath };
}

function configureUpdater(config) {
  const updater = tauriUpdaterPluginConfig(process.env, devConfig);
  config.plugins ??= {};
  config.plugins.updater = updater;

  if (updater.pubkey && (process.env.TAURI_SIGNING_PRIVATE_KEY || parseBoolean(process.env.TAURI_CREATE_UPDATER_ARTIFACTS))) {
    config.bundle ??= {};
    config.bundle.createUpdaterArtifacts = true;
  }
}

export function tauriUpdaterPluginConfig(env = process.env, devConfigOverride = {}) {
  const pubkey = env.TAURI_UPDATER_PUBKEY
    || devConfigOverride.tauri?.updater?.pubkey
    || "";
  if (!pubkey) {
    return { pubkey: "", endpoints: [] };
  }

  return {
    pubkey,
    endpoints: updaterEndpoints(env, devConfigOverride),
    windows: {
      installMode: env.TAURI_UPDATER_WINDOWS_INSTALL_MODE
        || devConfigOverride.tauri?.updater?.windows_install_mode
        || "passive",
    },
  };
}

function configureMacOSSigning(config) {
  if (process.platform !== "darwin") {
    return;
  }

  const signingIdentity = effectiveMacOSSigningIdentity(process.env);
  if (!signingIdentity) {
    return;
  }

  config.bundle ??= {};
  config.bundle.macOS ??= {};
  config.bundle.macOS.signingIdentity = signingIdentity;
}

export function effectiveMacOSSigningIdentity(env = process.env, devConfigOverride = devConfig) {
  return env.TAURI_MACOS_SIGNING_IDENTITY
    || env.APPLE_SIGNING_IDENTITY
    || devConfigOverride.apple?.signing?.signing_identity
    || "";
}

export function tauriChildEnv(env = process.env, platform = process.platform, devConfigOverride = devConfig) {
  const childEnv = { ...env };
  if (platform === "darwin") {
    const signingIdentity = effectiveMacOSSigningIdentity(env, devConfigOverride);
    if (signingIdentity) {
      childEnv.APPLE_SIGNING_IDENTITY = signingIdentity;
      childEnv.TAURI_MACOS_SIGNING_IDENTITY = signingIdentity;
    }
  }
  return childEnv;
}

async function cargoBuildEnv(env, platform, load) {
  const leasedCores = env.COMPUTE_LEASE_CORES;
  // The coordinator seeds Cargo from leased cores, not the leased memory.
  const leaseDefault = /^[1-9]\d*$/.test(leasedCores ?? "") && env.CARGO_BUILD_JOBS === leasedCores;
  if (
    (env.CARGO_BUILD_JOBS !== undefined && !leaseDefault) ||
    [env.CARGO_MAKEFLAGS, env.MAKEFLAGS].some((flags) => /--jobserver-(?:auth|fds)=/.test(flags ?? ""))
  ) {
    return env;
  }
  const GiB = 1024 ** 3;
  const nativeCores = os.availableParallelism();
  const { available, cores } = developmentResources({ env, platform, cores: nativeCores });
  if (await hasConfiguredCargoJobs(env)) {
    if (!leaseDefault) return env;
    const childEnv = { ...env };
    delete childEnv.CARGO_BUILD_JOBS;
    return childEnv;
  }
  const affordable = Math.max(1, Math.min(cores, Math.floor((available - GiB) / GiB)));
  const jobs = loadAwareCount(affordable, "Cargo build jobs", { env, ...load });
  if (jobs >= nativeCores && !leasedCores) return env;
  console.error(`Cargo build jobs: ${jobs} (automatic)`);
  return { ...env, CARGO_BUILD_JOBS: String(jobs) };
}

async function hasConfiguredCargoJobs(env) {
  const configDirs = [path.resolve(tauriDir, env.CARGO_HOME || path.join(os.homedir(), ".cargo"))];
  for (let dir = tauriDir; ; dir = path.dirname(dir)) {
    configDirs.push(path.join(dir, ".cargo"));
    if (dir === path.dirname(dir)) break;
  }
  for (const dir of new Set(configDirs)) {
    // Cargo prefers the extensionless form if both files are present.
    for (const name of ["config", "config.toml"]) {
      try {
        const config = parseToml(await readFile(path.join(dir, name), "utf8"));
        if (config.build?.jobs !== undefined) return true;
        break;
      } catch (error) {
        if (error.code !== "ENOENT") return true;
      }
    }
  }
  return false;
}

function updaterEndpoints(env = process.env, devConfigOverride = {}) {
  const configured = env.TAURI_UPDATER_ENDPOINTS
    || env.TAURI_UPDATER_ENDPOINT
    || devConfigOverride.tauri?.updater?.endpoints
    || devConfigOverride.tauri?.updater?.endpoint
    || "https://github.com/WGSExtract/wgsextract-cli/releases/latest/download/latest.json";
  return configured
    .split(/[\n,]/)
    .map((endpoint) => endpoint.trim())
    .filter(Boolean);
}

function parseBoolean(value) {
  return ["1", "true", "yes", "on"].includes(String(value || "").trim().toLowerCase());
}

// distributionSuffix: "none" intentionally disables suffix output; the sentinel is case-insensitive.
export function tauriProductName(appName, distributionSuffix) {
  const sanitizedSuffix = String(distributionSuffix ?? "").trim();
  const baseName = appNameWithoutDistributionSuffix(appName);
  if (sanitizedSuffix.toLowerCase() === NO_SUFFIX_SENTINEL) {
    return appNameWithDistributionSuffix(baseName, "");
  }
  return appNameWithDistributionSuffix(baseName, sanitizedSuffix);
}

function appNameWithoutDistributionSuffix(appName) {
  if (appName == null) {
    return null;
  }
  const strippedName = appName.trim();
  if (!strippedName) {
    return null;
  }
  const normalizedName = strippedName.toLowerCase();
  for (const suffix of [...distributionSuffixes].sort((left, right) => right.length - left.length)) {
    const normalizedSuffix = suffix.toLowerCase();
    if (normalizedName.endsWith(` ${normalizedSuffix}`)) {
      return strippedName.slice(0, -(suffix.length + 1)).trim() || strippedName;
    }
  }
  return strippedName;
}

function appNameWithDistributionSuffix(appName, suffix) {
  if (appName == null) {
    return null;
  }
  const strippedName = appName.trim();
  if (!strippedName) {
    return null;
  }
  const strippedSuffix = String(suffix ?? "").trim();
  if (!strippedSuffix) {
    return strippedName;
  }
  const normalizedName = strippedName.toLowerCase();
  const normalizedSuffix = strippedSuffix.toLowerCase();
  if (normalizedName.endsWith(` ${normalizedSuffix}`)) {
    return strippedName;
  }
  return `${strippedName} ${strippedSuffix}`;
}

function resolveEmbeddedBundlePath() {
  const configured = process.env.EMBEDDED_BUNDLE_PATH
    || process.env.PACKAGE_BUNDLE_PATH
    || devConfig.packaging?.embedded_bundle_path
    || "examples/WGSExtract";
  return resolveRepoPath(configured);
}

function resolveRepoPath(configuredPath) {
  const resolved = path.resolve(repoRoot, configuredPath);
  const relative = path.relative(repoRoot, resolved);
  if (relative.startsWith("..") || path.isAbsolute(relative)) {
    throw new Error(`Embedded bundle path must stay inside the repository: ${configuredPath}`);
  }
  return resolved;
}

function resolveAppName(bundlePath, defaultName) {
  const explicitAppName = process.env.PACKAGE_APP_NAME
    || process.env.EMBEDDED_APP_NAME
    || devConfig.packaging?.app_name;
  if (explicitAppName) {
    return explicitAppName;
  }
  return path.basename(bundlePath) || defaultName;
}

function resolveAppVersion(bundleMetadata, defaultVersion) {
  return process.env.PACKAGE_APP_VERSION
    || process.env.EMBEDDED_APP_VERSION
    || devConfig.packaging?.app_version
    || bundleMetadata.version
    || defaultVersion;
}

/**
 * Debug builds (`tauri dev`, `tauri build --debug`/`-d`) are development runs: main.rs gives them the development
 * data folder (cfg!(debug_assertions)), so they need the development identifier too, or their webview data and logs
 * would be the installed app's. `tauri dev --release` is a release build. Arguments after `--` go to Cargo.
 */
export function isDevelopmentBuild(argv) {
  const end = argv.indexOf("--");
  const tauriArgs = end === -1 ? argv : argv.slice(0, end);
  if (tauriArgs[0] === "dev") return !tauriArgs.includes("--release");
  return tauriArgs[0] === "build" && (tauriArgs.includes("--debug") || tauriArgs.includes("-d"));
}

/**
 * A development run's identifier, so its webview data and logs stay apart from the installed app's (and both can
 * run at once); its backend data folder is apart too (main.rs's APP_DATA_NAME).
 */
export function devAppIdentifier(identifier, development) {
  return development ? `${identifier}.dev` : identifier;
}

function resolveAppIdentifier(defaultIdentifier) {
  return process.env.PACKAGE_APP_IDENTIFIER
    || process.env.EMBEDDED_APP_IDENTIFIER
    || devConfig.packaging?.app_identifier
    || defaultIdentifier;
}

async function cleanupGeneratedFiles() {
  await rm(generatedConfigPath, { force: true });
  await rm(generatedBrandingPath, { force: true });
  await rm(generatedBundlePath, { recursive: true, force: true });
}

async function loadDevConfig() {
  try {
    const text = await readFile(devConfigPath, "utf8");
    return parseSimpleToml(text);
  } catch {
    return {};
  }
}

function parseSimpleToml(text) {
  const root = {};
  let section = root;
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      continue;
    }
    if (line.startsWith("[") && line.endsWith("]")) {
      const parts = line.slice(1, -1).split(".").map((value) => value.trim()).filter(Boolean);
      section = root;
      for (const part of parts) {
        section[part] ??= {};
        section = section[part];
      }
      continue;
    }
    const separator = line.indexOf("=");
    if (separator < 0) {
      continue;
    }
    const key = line.slice(0, separator).trim();
    let value = line.slice(separator + 1).trim();
    if (value.startsWith('"')) {
      section[key] = parseQuotedString(value);
    } else {
      const commentIndex = value.indexOf(" #");
      if (commentIndex >= 0) {
        value = value.slice(0, commentIndex).trim();
      }
      section[key] = value;
    }
  }
  return root;
}

function parseQuotedString(value) {
  let escaped = false;
  for (let index = 1; index < value.length; index += 1) {
    const char = value[index];
    if (escaped) {
      escaped = false;
    } else if (char === "\\") {
      escaped = true;
    } else if (char === '"') {
      return value.slice(1, index).replace(/\\"/g, '"').replace(/\\\\/g, '\\');
    }
  }
  return value;
}

function run(command, commandArgs, options) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, commandArgs, { stdio: "inherit", ...options });
    child.on("error", reject);
    child.on("exit", (code) => {
      if (code === 0) {
        resolve();
      } else {
        reject(new Error(`${command} exited with ${code}`));
      }
    });
  });
}

function isMainModule() {
  return Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
}


async function copyGitFiltered(src, dest, repoRoot) {
  const relSrc = path.relative(repoRoot, src);
  if (relSrc.startsWith("..") || path.isAbsolute(relSrc)) {
    return false;
  }
  let stdout;
  try {
    ({ stdout } = await execFileAsync(
      "git",
      ["ls-files", "--cached", "--others", "--exclude-standard", "--", relSrc],
      { cwd: repoRoot }
    ));
  } catch (err) {
    console.warn(`Git-filtered copy failed for ${src}: ${err}`);
    return false;
  }
  const files = stdout.split(/\r?\n/).map((f) => f.trim()).filter(Boolean);
  if (files.length === 0) {
    return false;
  }
  await rm(dest, { recursive: true, force: true });
  for (const f of files) {
    const fileSrc = path.join(repoRoot, f);
    const relToSrc = path.relative(src, fileSrc);
    if (relToSrc.startsWith("..") || path.isAbsolute(relToSrc)) {
      continue;
    }
    if (!existsSync(fileSrc)) {
      // Tracked files deleted in the working tree are still listed by `git ls-files --cached`.
      continue;
    }
    const fileDest = path.join(dest, relToSrc);
    await mkdir(path.dirname(fileDest), { recursive: true });
    await cp(fileSrc, fileDest);
  }
  return true;
}
