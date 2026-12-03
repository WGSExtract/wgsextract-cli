import { spawn, spawnSync } from "node:child_process";
import { utimesSync, watch } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { watchStyles } from "./web-styles.mjs";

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

/**
 * Call `onChange` once a burst of edits under the bundle folder settles. The
 * server copies the bundle into its workspace only when it starts, so a page,
 * string or script edit is invisible until it restarts. Dotfiles and Python
 * caches are not the bundle's content. Returns the watcher, to close.
 */
export function watchBundle(bundleDir, onChange, { debounceMs = 300 } = {}) {
  let timer;
  const watcher = watch(bundleDir, { recursive: true }, (_event, name) => {
    const parts = String(name ?? "").split(/[\\/]/);
    if (parts.some((part) => part.startsWith(".") || part === "__pycache__")) return;
    clearTimeout(timer);
    timer = setTimeout(onChange, debounceMs);
  });
  watcher.on("close", () => clearTimeout(timer));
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

function terminateChild(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return;
  if (process.platform === "win32") {
    // Node's watch server has its own child; terminate the entire owned tree.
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
  // Wait for tsc --watch's initial emit before starting node --watch so it
  // does not immediately restart the server with a new API token after launch.
  const initialCompile = await waitForCompilerReady(compiler);
  if (!initialCompile.ready) {
    styles.close();
    process.exitCode = initialCompile.exitCode;
  } else {
    const server = spawn(process.execPath, [
      "--watch", ...(process.platform === "linux" ? [] : ["--watch-path=dist/web/src/server"]),
      "dist/web/src/server/main.js", ...serverArgs,
    ], { cwd: appRoot, stdio: ["inherit", openBrowser ? "pipe" : "inherit", "inherit"], env: { ...process.env, WEBUI_DEV_RELOAD: "1" } });
    const runner = supervise([compiler, server]);
    if (openBrowser) {
      server.stdout.pipe(process.stdout);
      void openWhenReady(server.stdout, async (url) => {
        const { openSystemBrowser } = await import("../dist/web/src/server/system-browser.js");
        await openSystemBrowser(url);
      }).catch((error) => {
        console.error(`Could not open development browser: ${error.message}`);
        runner.stop(1);
      });
    }

    // A bundle edit restarts the server, as a server edit does: touching its
    // entry point trips node --watch, and the restart re-copies the bundle and
    // reloads the browser.
    // The server runs in appRoot and resolves a relative --bundle there too.
    const bundleDir = bundleArgument(serverArgs, appRoot);
    const entry = path.join(appRoot, "dist", "web", "src", "server", "main.js");
    const bundleWatcher = bundleDir
      ? watchBundle(bundleDir, () => {
        console.log(`Bundle changed in ${bundleDir}; restarting the server.`);
        const now = new Date();
        try {
          utimesSync(entry, now, now);
        } catch (error) {
          console.error(`Could not restart the server for the bundle change: ${error.message}`);
        }
      })
      : null;
    try {
      process.exitCode = await runner.done;
    } finally {
      bundleWatcher?.close();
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
    await runClassic(appRoot, ui === "classic" ? ["--ui", "classic", ...args] : args);
  }
}
