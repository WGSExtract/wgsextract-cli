import { spawn, spawnSync } from "node:child_process";
import { utimesSync, watch } from "node:fs";
import path from "node:path";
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
    for (const child of children) {
      if (!child.pid || child.exitCode !== null || child.signalCode !== null) continue;
      if (process.platform === "win32") {
        // Node's watch server has its own child; terminate the entire owned tree.
        spawnSync("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
      } else {
        child.kill("SIGTERM");
      }
    }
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

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const appRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const styles = watchStyles();
  const compiler = spawn(process.execPath, [
    "node_modules/typescript/bin/tsc", "-p", "tsconfig.json",
    "--watch", "--preserveWatchOutput",
  ], { cwd: appRoot, stdio: "inherit" });
  const server = spawn(process.execPath, [
    "--watch", ...(process.platform === "linux" ? [] : ["--watch-path=dist/web/src/server"]),
    "dist/web/src/server/main.js", ...process.argv.slice(2),
  ], { cwd: appRoot, stdio: "inherit", env: { ...process.env, WEBUI_DEV_RELOAD: "1" } });
  // A bundle edit restarts the server, as a server edit does: touching its
  // entry point trips node --watch, and the restart re-copies the bundle and
  // reloads the browser.
  // The server runs in appRoot and resolves a relative --bundle there too.
  const bundleDir = bundleArgument(process.argv.slice(2), appRoot);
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
    process.exitCode = await supervise([compiler, server]).done;
  } finally {
    bundleWatcher?.close();
    styles.close();
  }
}
