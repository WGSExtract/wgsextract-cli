import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, readlinkSync, watch } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { watchStyles } from "./web-styles.mjs";
import { defaultDesktopDaemonArgs, ensureWgsextractd } from "./wgsextractd-bin.mjs";

/** The folder `--bundle PATH` (or `--bundle=PATH`) names, resolved against `cwd`; null without one. */
export function bundleArgument(argv, cwd = process.cwd()) {
  for (let index = 0; index < argv.length; index++) {
    const arg = argv[index];
    if (arg === "--bundle" && index + 1 < argv.length) return path.resolve(cwd, argv[index + 1]);
    if (arg.startsWith("--bundle=")) return path.resolve(cwd, arg.slice("--bundle=".length));
  }

  return null;
}

export function uiArgument(argv) {
  const index = argv.indexOf("--ui");
  if (index === -1) return { ui: undefined, args: argv };
  const ui = argv[index + 1];
  if (ui !== "classic" && ui !== "next") throw new Error("--ui must be followed by 'classic' or 'next'.");
  const args = argv.filter((_, position) => position !== index && position !== index + 1);
  if (args.includes("--ui")) throw new Error("Specify --ui at most once.");
  return { ui, args };
}

const TRANSIENT_SNAPSHOT_ERRORS = new Set(["EBUSY", "EACCES", "EPERM"]);
const MAX_SNAPSHOT_RETRIES = 5;

function isIgnoredBundlePart(part) {
  return part.startsWith(".") || part === "__pycache__";
}

function isIgnoredBundlePath(name) {
  if (!name) return false;
  return String(name).split(/[\\/]/).some(isIgnoredBundlePart);
}

/**
 * Digest the bundle's non-ignored directory entries and file contents so delayed
 * duplicate or metadata-only fs.watch notifications do not trigger extra reloads.
 */
function trySnapshotBundle(bundleDir) {
  const hash = createHash("sha256");
  const walk = (dir, relDir) => {
    const entries = readdirSync(dir, { withFileTypes: true }).sort((a, b) => (
      a.name < b.name ? -1 : a.name > b.name ? 1 : 0
    ));
    for (const entry of entries) {
      if (isIgnoredBundlePart(entry.name)) continue;
      const relPath = relDir ? `${relDir}/${entry.name}` : entry.name;
      const fullPath = path.join(dir, entry.name);
      try {
        if (entry.isDirectory()) {
          hash.update(`d\0${relPath}\n`);
          walk(fullPath, relPath);
        } else if (entry.isSymbolicLink()) {
          hash.update(`l\0${relPath}\0${readlinkSync(fullPath)}\n`);
        } else if (entry.isFile()) {
          const bytes = readFileSync(fullPath);
          hash.update(`f\0${relPath}\0${bytes.length}\0`);
          hash.update(bytes);
          hash.update("\n");
        }
      } catch (error) {
        if (error && (error.code === "ENOENT" || error.code === "ENOTDIR")) continue;
        throw error;
      }
    }
  };
  try {
    walk(bundleDir, "");
    return { status: "ok", digest: hash.digest("hex") };
  } catch (error) {
    if (error && error.code === "ENOENT") return { status: "missing" };
    if (error && TRANSIENT_SNAPSHOT_ERRORS.has(error.code)) return { status: "retry" };
    return { status: "error" };
  }
}

/**
 * Call `onChange` once a burst of edits under the bundle folder settles. Dotfiles
 * and Python caches are not the bundle's content. Returns the watcher, to close.
 */
export function watchBundle(bundleDir, onChange, { debounceMs = 300 } = {}) {
  let timer;
  let closed = false;
  let retries = 0;
  let lastSnapshot = null;

  const flush = () => {
    timer = undefined;
    if (closed) return;
    const result = trySnapshotBundle(bundleDir);
    if (result.status === "retry") {
      if (retries < MAX_SNAPSHOT_RETRIES) {
        retries += 1;
        timer = setTimeout(flush, debounceMs);
        return;
      }
      retries = 0;
      onChange();
      return;
    }
    retries = 0;
    if (result.status === "missing") return;
    if (result.status === "ok") {
      if (result.digest === lastSnapshot) return;
      lastSnapshot = result.digest;
    }
    onChange();
  };

  const schedule = () => {
    if (closed) return;
    clearTimeout(timer);
    retries = 0;
    timer = setTimeout(flush, debounceMs);
  };

  const watcher = watch(bundleDir, { recursive: true }, (_event, name) => {
    if (isIgnoredBundlePath(name)) return;
    schedule();
  });

  const initial = trySnapshotBundle(bundleDir);
  if (initial.status === "ok") lastSnapshot = initial.digest;

  const stopTimer = () => {
    closed = true;
    clearTimeout(timer);
    timer = undefined;
  };
  watcher.on("close", stopTimer);
  const closeWatcher = watcher.close.bind(watcher);
  watcher.close = () => {
    stopTimer();
    return closeWatcher();
  };
  return watcher;
}

export async function waitForLine(output, pattern) {
  const lines = createInterface({ input: output });
  try {
    for await (const line of lines) {
      const match = pattern.exec(line);
      if (match) return match;
    }
    return null;
  } finally {
    lines.close();
    // readline.close() pauses its input, which must keep forwarding child logs.
    output.resume();
  }
}

export function browserUrlFor(advertised) {
  const url = new URL(advertised);
  if (url.hostname === "0.0.0.0") url.hostname = "127.0.0.1";
  else if (url.hostname === "[::]") url.hostname = "[::1]";
  return url;
}

export async function openWhenReady(output, openBrowser) {
  const match = await waitForLine(output, /^WGS Extract GUI Web UI: (http:\/\/\S+\/)$/);
  if (match) await openBrowser(browserUrlFor(match[1]));
}

function openSystemBrowser(url) {
  const target = String(url);
  if (process.platform === "darwin") {
    spawn("open", [target], { stdio: "ignore", detached: true }).unref();
  } else if (process.platform === "win32") {
    spawn("cmd.exe", ["/c", "start", "", target], { stdio: "ignore", detached: true, windowsHide: true }).unref();
  } else {
    spawn("xdg-open", [target], { stdio: "ignore", detached: true }).unref();
  }
}

function terminateChild(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return;
  if (process.platform === "win32") {
    spawnSync("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
  } else {
    child.kill("SIGTERM");
  }
}

async function waitForCompilerReady(compiler) {
  let exitCode = null;
  let spawnError = null;
  const onInterrupt = () => { exitCode = 130; terminateChild(compiler); };
  const onTerminate = () => { exitCode = 143; terminateChild(compiler); };
  const onError = (error) => {
    spawnError = error;
    console.error(`Could not start development process: ${error.message}`);
  };
  process.on("SIGINT", onInterrupt);
  process.on("SIGTERM", onTerminate);
  compiler.on("error", onError);
  try {
    const match = await waitForLine(compiler.stdout, /Watching for file changes\./);
    if (match && exitCode === null && !spawnError) return { ready: true, exitCode: 0 };
    if (compiler.exitCode === null && compiler.signalCode === null && !spawnError) {
      await new Promise((resolve) => compiler.once("close", resolve));
    }
    return { ready: false, exitCode: exitCode ?? compiler.exitCode ?? 1 };
  } finally {
    process.removeListener("SIGINT", onInterrupt);
    process.removeListener("SIGTERM", onTerminate);
    compiler.removeListener("error", onError);
  }
}

export function supervise(children) {
  let stopping = false;
  let exitCode = 0;
  let remaining = children.length;
  let resolveDone;
  const done = new Promise((resolve) => { resolveDone = resolve; });
  const onInterrupt = () => stop(130);
  const onTerminate = () => stop(143);
  process.on("SIGINT", onInterrupt);
  process.on("SIGTERM", onTerminate);

  function stop(code) {
    if (stopping) return;
    stopping = true;
    exitCode = code;
    for (const child of children) terminateChild(child);
  }

  for (const child of children) {
    child.on("error", (error) => {
      console.error(`Could not start development process: ${error.message}`);
      stop(1);
    });
    child.on("close", (code) => {
      if (!stopping) stop(code ?? 1);
      if (--remaining === 0) {
        process.removeListener("SIGINT", onInterrupt);
        process.removeListener("SIGTERM", onTerminate);
        resolveDone(exitCode);
      }
    });
  }
  return { done, stop };
}

async function runClassic(appRoot, argv) {
  const openBrowser = argv.includes("--open");
  const serverArgs = argv.filter((arg) => arg !== "--open");
  const styles = watchStyles();
  const compiler = spawn(process.execPath, [
    "node_modules/typescript/bin/tsc", "-p", "tsconfig.json",
    "--watch", "--preserveWatchOutput",
  ], { cwd: appRoot, stdio: ["inherit", "pipe", "inherit"] });
  compiler.stdout.pipe(process.stdout);
  const initialCompile = await waitForCompilerReady(compiler);
  if (!initialCompile.ready) {
    styles.close();
    process.exitCode = initialCompile.exitCode;
  } else {
    const daemonBin = ensureWgsextractd();
    const daemonArgs = defaultDesktopDaemonArgs(serverArgs);
    const server = spawn(daemonBin, daemonArgs, {
      cwd: appRoot,
      stdio: ["inherit", openBrowser ? "pipe" : "inherit", "inherit"],
    });
    const runner = supervise([compiler, server]);
    if (openBrowser) {
      server.stdout.pipe(process.stdout);
      void openWhenReady(server.stdout, async (url) => {
        openSystemBrowser(url);
      }).catch((error) => {
        console.error(`Could not open development browser: ${error.message}`);
        runner.stop(1);
      });
    }

    try {
      process.exitCode = await runner.done;
    } finally {
      styles.close();
    }
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const { ui, args } = uiArgument(process.argv.slice(2));
  if (ui === "next") {
    const nextRoot = path.resolve(appRoot, "../next");
    const child = spawn(process.execPath, ["scripts/dev.mjs", ...args], { cwd: nextRoot, stdio: "inherit" });
    process.exitCode = await supervise([child]).done;
  } else {
    await runClassic(appRoot, args);
  }
}
