import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { spawn } from "node:child_process";
import { EventEmitter, once } from "node:events";
import { mkdir, mkdtemp, open, rm, utimes, writeFile } from "node:fs/promises";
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

/** Replace a file's text without truncating it first, as writeFile does: a watcher flush
 * still pending from earlier events could count the empty file as an edit of its own. */
async function overwrite(file, text) {
  const handle = await open(file, "r+");
  try {
    await handle.write(text, 0);
  } finally {
    await handle.close();
  }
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
    const writes = await Promise.allSettled([
      writeFile(path.join(dir, "pages", "extract-vcf.json"), "{}"),
      writeFile(path.join(dir, "strings.en.toml"), ""),
    ]);
    const failedWrite = writes.find((result) => result.status === "rejected");
    if (failedWrite) throw failedWrite.reason;
    await eventually(() => changes > 0, 5000, pollMs);
    await pause(quietMs);
    assert.equal(changes, 1);
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});

function createFakeWatchImpl() {
  let listener = null;
  const fakeWatcher = new EventEmitter();
  fakeWatcher.closed = false;
  fakeWatcher.close = () => {
    if (fakeWatcher.closed) return;
    fakeWatcher.closed = true;
    fakeWatcher.emit("close");
  };
  return {
    watchImpl(_dir, _options, onEvent) {
      listener = onEvent;
      return fakeWatcher;
    },
    emit(event, filename) {
      assert.ok(listener, "watchImpl listener was not registered");
      listener(event, filename);
    },
    fakeWatcher,
  };
}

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
    await overwrite(pageFile, "{}");
    await writeFile(path.join(dir, "pages", ".workspace-sync.json"), "{}");
    await pause(quietMs);
    assert.equal(changes, 1);

    // A subsequent real content edit still triggers the next reload.
    await overwrite(pageFile, '{"title":"Updated"}');
    await eventually(() => changes > 1, 5000, pollMs);
    await pause(quietMs);
    assert.equal(changes, 2);
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("#2722: watchBundle deterministically deduplicates identical-content notifications and streams large files", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const dir = await mkdtemp(path.join(tmpdir(), "dev-bundle-det-"));
  const pageFile = path.join(dir, "pages", "extract-vcf.json");
  const largeFile = path.join(dir, "pages", "large.bin");
  await mkdir(path.join(dir, "pages"));
  const fake = createFakeWatchImpl();
  let changes = 0;
  const watcher = watchBundle(dir, () => { changes += 1; }, { debounceMs: 300, watchImpl: fake.watchImpl });
  try {
    // Coalesce a burst into one notification once debounce settles.
    await writeFile(pageFile, "{}");
    fake.emit("rename", "pages/extract-vcf.json");
    t.mock.timers.tick(150);
    assert.equal(changes, 0);
    await writeFile(path.join(dir, "strings.en.toml"), "");
    fake.emit("change", "strings.en.toml");
    t.mock.timers.tick(299);
    assert.equal(changes, 0);
    t.mock.timers.tick(1);
    assert.equal(changes, 1);

    // Explicit delayed duplicate notification after settle must not trigger a second reload.
    fake.emit("change", "pages/extract-vcf.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 1);

    // Directory-level events caused by nested dotfiles must also be ignored.
    await writeFile(path.join(dir, "pages", ".workspace-sync.json"), "{}");
    fake.emit("change", "pages");
    fake.emit("change", null);
    t.mock.timers.tick(300);
    assert.equal(changes, 1);

    // Real edit (> 64 KiB to exercise multi-chunk streaming) triggers the next reload.
    const largePayload = Buffer.alloc(130 * 1024, 0x61);
    await writeFile(largeFile, largePayload);
    fake.emit("change", "pages/large.bin");
    t.mock.timers.tick(300);
    assert.equal(changes, 2);

    // Trailing duplicate notification on unchanged large file is suppressed.
    fake.emit("change", "pages/large.bin");
    t.mock.timers.tick(300);
    assert.equal(changes, 2);

    // Flipping a byte beyond the first 64 KiB chunk triggers a reload.
    largePayload[129 * 1024] = 0x62;
    await writeFile(largeFile, largePayload);
    fake.emit("change", "pages/large.bin");
    t.mock.timers.tick(300);
    assert.equal(changes, 3);

    // Closing the watcher synchronously cancels any pending debounced flush.
    await writeFile(pageFile, '{"title":"AfterClose"}');
    fake.emit("change", "pages/extract-vcf.json");
    watcher.close();
    t.mock.timers.tick(300);
    assert.equal(changes, 3);

    // Root ENOTDIR (bundle path is a regular file) is treated as missing, not an error reload.
    const fileRootFake = createFakeWatchImpl();
    let fileRootChanges = 0;
    const fileRootWatcher = watchBundle(pageFile, () => { fileRootChanges += 1; }, {
      debounceMs: 300,
      watchImpl: fileRootFake.watchImpl,
    });
    try {
      fileRootFake.emit("change", "extract-vcf.json");
      t.mock.timers.tick(300);
      assert.equal(fileRootChanges, 0);
    } finally {
      fileRootWatcher.close();
    }
  } finally {
    watcher.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("#2722: watchBundle clears lastSnapshot after unreadable-snapshot notifications so reverting triggers onChange", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fake = createFakeWatchImpl();
  let current = { status: "ok", digest: "digest-A" };
  let changes = 0;
  const watcher = watchBundle("/virtual/bundle", () => { changes += 1; }, {
    debounceMs: 300,
    watchImpl: fake.watchImpl,
    snapshotImpl: () => current,
  });
  try {
    // Non-retryable error notifies onChange and clears lastSnapshot so reverting to A still notifies.
    current = { status: "error" };
    fake.emit("change", "pages/a.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 1);

    current = { status: "ok", digest: "digest-A" };
    fake.emit("change", "pages/a.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 2);

    // Subsequent duplicate with digest-A is suppressed once digest-A is recorded again.
    fake.emit("change", "pages/a.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 2);

    // Retry exhaustion notifies onChange and clears lastSnapshot so reverting to A still notifies.
    current = { status: "retry" };
    fake.emit("change", "pages/a.json");
    for (let retry = 0; retry < 5; retry++) {
      t.mock.timers.tick(300);
      assert.equal(changes, 2);
    }
    t.mock.timers.tick(300);
    assert.equal(changes, 3);

    current = { status: "ok", digest: "digest-A" };
    fake.emit("change", "pages/a.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 4);

    // Transient retry recovers once snapshot succeeds with a new digest.
    current = { status: "retry" };
    fake.emit("change", "pages/a.json");
    t.mock.timers.tick(300);
    assert.equal(changes, 4);
    current = { status: "ok", digest: "digest-B" };
    t.mock.timers.tick(300);
    assert.equal(changes, 5);
  } finally {
    watcher.close();
  }
});

test("#2722: watchBundle hashes symlinked regular-file contents and tolerates cyclic symlinks", async (t) => {
  const { symlink } = await import("node:fs/promises");
  const root = await mkdtemp(path.join(tmpdir(), "wgsextract-dev-symlink-"));
  const targetDir = path.join(root, ".source");
  const targetFile = path.join(targetDir, "page.json");
  const linkFile = path.join(root, "page.json");
  const loopLink = path.join(root, "loop.json");
  await mkdir(targetDir, { recursive: true });
  await writeFile(targetFile, '{"v":1}\n');
  try {
    await symlink(targetFile, linkFile);
    await symlink(loopLink, loopLink);
  } catch (error) {
    await rm(root, { recursive: true, force: true });
    if (error && (error.code === "EPERM" || error.code === "EACCES")) {
      t.skip("symlink creation requires elevated privilege on this host");
      return;
    }
    throw error;
  }

  t.mock.timers.enable({ apis: ["setTimeout"] });
  let listener;
  const watcher = watchBundle(root, () => {
    changes += 1;
  }, {
    debounceMs: 100,
    watchImpl: (_dir, _opts, fn) => {
      listener = fn;
      return {
        on() {
          return this;
        },
        close() {},
      };
    },
  });
  let changes = 0;

  try {
    assert.ok(listener);
    // Identical target content -> deduplicated (0 reloads).
    listener("change", "page.json");
    t.mock.timers.tick(100);
    assert.equal(changes, 0);

    // Editing the symlinked target file changes the digest -> triggers reload.
    await writeFile(targetFile, '{"v":2}\n');
    listener("change", "page.json");
    t.mock.timers.tick(100);
    assert.equal(changes, 1);

    // Delayed duplicate notification after the edit -> deduplicated.
    listener("change", "page.json");
    t.mock.timers.tick(100);
    assert.equal(changes, 1);
  } finally {
    watcher.close();
    await rm(root, { recursive: true, force: true });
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
