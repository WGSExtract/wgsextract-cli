import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import test from "node:test";
import { bundleArgument, openWhenReady, supervise, uiArgument, waitForLine, watchBundle } from "../scripts/dev.mjs";
import { defaultAppSupportDir, defaultDesktopDaemonArgs } from "../scripts/wgsextractd-bin.mjs";

test("#1993: preview flag forwards only the remaining development options", () => {
  assert.deepEqual(uiArgument(["--open", "--ui", "next", "--port", "8791"]), { ui: "next", args: ["--open", "--port", "8791"] });
  assert.throws(() => uiArgument(["--ui", "other"]));
  assert.throws(() => uiArgument(["--ui", "next", "--ui", "classic"]));
});

test("waitForLine resolves on match and keeps subsequent logs flowing", { timeout: 5000 }, async () => {
  const output = new PassThrough();
  let logs = "";
  output.on("data", (chunk) => { logs += chunk; });
  const ready = waitForLine(output, /Watching for file changes\./);
  output.write("Starting compilation in watch mode...\n");
  output.write("Found 0 errors. Watching for file changes.\n");
  const match = await ready;
  assert.ok(match);
  output.end("File change detected.\n");
  await once(output, "end");
  assert.match(logs, /File change detected\./);
});

test("browser dev mode waits for readiness and keeps logs flowing after server reload", { timeout: 5000 }, async () => {
  const output = new PassThrough();
  const opened = [];
  let logs = "";
  output.on("data", (chunk) => { logs += chunk; });
  const ready = openWhenReady(output, async (url) => { opened.push(url.href); });
  output.write("Starting compiler\n");
  assert.deepEqual(opened, []);
  output.write("WGS Extract GUI Web UI: http://127.0.0.1:");
  output.write("9123/\n");
  await ready;
  output.end("WGS Extract GUI Web UI: http://127.0.0.1:9123/\n");
  await once(output, "end");
  assert.deepEqual(opened, ["http://127.0.0.1:9123/"]);
  assert.equal(logs.split("WGS Extract GUI Web UI:").length - 1, 2);
});

test("browser dev mode opens bracketed IPv6 and loopback URLs for wildcard bind hosts", { timeout: 5000 }, async () => {
  for (const [advertised, expected] of [
    ["http://127.0.0.1:8787/", "http://127.0.0.1:8787/"],
    ["http://[::1]:8787/", "http://[::1]:8787/"],
    ["http://0.0.0.0:8787/", "http://127.0.0.1:8787/"],
    ["http://[::]:8787/", "http://[::1]:8787/"],
  ]) {
    const output = new PassThrough();
    const opened = [];
    const ready = openWhenReady(output, async (url) => { opened.push(url.href); });
    output.end(`WGS Extract GUI Web UI: ${advertised}\n`);
    await ready;
    assert.deepEqual(opened, [expected]);
  }
});

test("browser dev mode reports launcher errors", async () => {
  const output = new PassThrough();
  const ready = openWhenReady(output, async () => { throw new Error("Browser unavailable"); });
  output.end("WGS Extract GUI Web UI: http://127.0.0.1:8787/\n");
  await assert.rejects(ready, /Browser unavailable/);
});

function waitingChild() {
  return spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
}

test("development runner stops the sibling when one child fails", { timeout: 15000 }, async () => {
  const sibling = waitingChild();
  const failing = spawn(process.execPath, ["-e", "process.exit(7)"], { stdio: "ignore" });
  assert.equal(await supervise([sibling, failing]).done, 7);
  assert.ok(sibling.exitCode !== null || sibling.signalCode !== null);
});

test("development runner stops siblings on a spawn failure", { timeout: 15000 }, async () => {
  const sibling = waitingChild();
  const missing = spawn("wgsextract-gui-nonexistent-test-executable", [], { stdio: "ignore" });
  assert.equal(await supervise([sibling, missing]).done, 1);
  assert.ok(sibling.exitCode !== null || sibling.signalCode !== null);
});

test("development runner's explicit stop waits for child cleanup", { timeout: 15000 }, async () => {
  const children = [waitingChild(), waitingChild()];
  const runner = supervise(children);
  runner.stop(130);
  assert.equal(await runner.done, 130);
  for (const child of children) assert.ok(child.exitCode !== null || child.signalCode !== null);
});

test("development runner finds the bundle folder it serves", () => {
  const cwd = path.resolve("/work/gui/app");
  assert.equal(bundleArgument(["--bundle", "../examples/WGSExtract", "--port", "8790"], cwd), path.resolve(cwd, "../examples/WGSExtract"));
  assert.equal(bundleArgument(["--port", "8790", "--bundle=../b"], cwd), path.resolve(cwd, "../b"));
  assert.equal(bundleArgument(["--port", "8790"], cwd), null);
});

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Wait until `check()` holds, or `ms` pass: file events arrive late on macOS (FSEvents). */
async function eventually(check, ms = 5000, pollMs = 50) {
  for (const end = Date.now() + ms; Date.now() < end && !check();) await pause(pollMs);
}

function bundleWatchTimings() {
  const isDarwin = process.platform === "darwin";
  const isWin32 = process.platform === "win32";
  return {
    debounceMs: isDarwin ? 400 : isWin32 ? 300 : 80,
    initialSettleMs: isDarwin ? 1000 : isWin32 ? 100 : 30,
    quietMs: isDarwin ? 1000 : isWin32 ? 500 : 180,
    pollMs: isDarwin ? 50 : isWin32 ? 25 : 15,
  };
}

test("a bundle edit restarts the development server once it settles", { timeout: 20000 }, async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "dev-bundle-"));
  await mkdir(path.join(dir, "pages"));
  const { debounceMs, initialSettleMs, quietMs, pollMs } = bundleWatchTimings();
  let changes = 0;
  const watcher = watchBundle(dir, () => { changes += 1; }, { debounceMs });
  try {
    // FSEvents may still report the folder being made; count only from here.
    await pause(initialSettleMs);
    changes = 0;
    await writeFile(path.join(dir, ".workspace-sync.json"), "{}"); // not bundle content
    await pause(quietMs);
    assert.equal(changes, 0);
    // A page and its strings saved together are one restart, not two.
    await Promise.all([
      writeFile(path.join(dir, "pages", "extract-vcf.json"), "{}"),
      writeFile(path.join(dir, "strings.en.toml"), ""),
    ]);
    await eventually(() => changes > 0, 5000, pollMs);
    await pause(quietMs);
    assert.equal(changes, 1);
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("#2722: watchBundle ignores delayed duplicate and metadata-only notifications after an edit settles", { timeout: 20000 }, async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "dev-bundle-dup-"));
  const pageFile = path.join(dir, "pages", "extract-vcf.json");
  await mkdir(path.join(dir, "pages"));
  const { debounceMs, initialSettleMs, quietMs, pollMs } = bundleWatchTimings();
  let changes = 0;
  const watcher = watchBundle(dir, () => { changes += 1; }, { debounceMs });
  try {
    await pause(initialSettleMs);
    changes = 0;
    await writeFile(pageFile, "{}");
    await eventually(() => changes > 0, 5000, pollMs);
    assert.equal(changes, 1);

    // Delayed metadata/duplicate fs.watch notifications and nested dotfiles must not trigger a second reload.
    const later = new Date(Date.now() + 2000);
    await utimes(pageFile, later, later);
    await writeFile(pageFile, "{}");
    await writeFile(path.join(dir, "pages", ".workspace-sync.json"), "{}");
    await pause(quietMs);
    assert.equal(changes, 1);

    // A subsequent real content edit still triggers the next reload.
    await writeFile(pageFile, '{"title":"Updated"}');
    await eventually(() => changes > 1, 5000, pollMs);
    await pause(quietMs);
    assert.equal(changes, 2);
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("defaultDesktopDaemonArgs supplies --app-support-dir unless storage flags are already explicit", () => {
  const env = { XDG_DATA_HOME: "/tmp/xdg-data", WGSEXTRACT_GUI_APP_DATA_NAME: "wgsextract-gui-dev-smoke" };
  const expectedSupport = defaultAppSupportDir(env, "linux");
  assert.equal(expectedSupport, path.join("/tmp/xdg-data", "wgsextract-gui-dev-smoke"));

  const withDefault = defaultDesktopDaemonArgs(["--bundle", "examples/GitHelper", "--port", "0"], { env, platform: "linux" });
  const supportIndex = withDefault.indexOf("--app-support-dir");
  assert.notEqual(supportIndex, -1);
  assert.equal(withDefault[supportIndex + 1], expectedSupport);

  for (const explicit of [
    ["--app-support-dir", "/custom/support"],
    ["--app-support-dir=/custom/support"],
    ["--workspace-dir", "/custom/workspace"],
    ["--jobs-dir", "/custom/jobs", "--library-registry", "/custom/library.json"],
  ]) {
    const args = defaultDesktopDaemonArgs(explicit, { env, platform: "linux" });
    const count = args.filter((item) => item === "--app-support-dir" || item.startsWith("--app-support-dir=")).length;
    assert.equal(count, explicit.some((item) => item.startsWith("--app-support-dir")) ? 1 : 0);
  }
});
