import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { availableParallelism, tmpdir } from "node:os";
import path from "node:path";
import test, { after, before, describe } from "node:test";
import { pathToFileURL } from "node:url";
import { launchBrowser } from "./browser.mjs";
import { buildProductionPicker } from "./production-picker-build.mjs";

const SUITE_CONCURRENCY = Math.min(5, Math.max(2, availableParallelism()));
const MAX_POSIX_PID = 0x7fffffff;
const DAEMON_TERM_WAIT_MS = 5_000;
const DAEMON_KILL_WAIT_MS = 5_000;

let production;
let sharedBrowser;
let startWgsextractdFn;
let appSupportDirectoryForFn;
let daemonBinary;

const outputName = "fixture.html";
const pickedManifest = "manifest.json";
const alternateManifest = "Manifest.json";
const connectionConfig = "config.toml";
const rootName = "picker-fixtures";
const jobId = "20261204-000000-000001";
const fullLog = "Complete job log\nSecond line\n";

async function runConcurrent(promises, message = "Concurrent operations failed") {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, message);
  return results.map((result) => result.value);
}

const manifestPayload = JSON.stringify({
  id: "wgs-extract",
  displayName: "Picker fixture",
  summary: "Browser picker test",
  pages: [
    {
      id: "main",
      title: "Main",
      summary: "Fixture page",
      sections: [{ id: "main", controls: [{ kind: "path", id: "input-file", label: "Input file", pathType: "file" }] }],
    },
  ],
});

const pickedBundleManifestPayload = JSON.stringify({
  id: "picked-fixture",
  displayName: "Picked Fixture",
  summary: "Picked bundle fixture",
  pages: [
    {
      id: "main",
      title: "Main",
      summary: "Picked main page",
      sections: [{ id: "main", controls: [] }],
    },
  ],
});

function assertValidDaemonPid(pid) {
  if (!Number.isInteger(pid) || pid < 2 || pid > MAX_POSIX_PID) {
    throw new RangeError(`Refusing to signal wgsextractd with invalid PID: ${String(pid)}`);
  }
}

function isRunning(child) {
  return child.exitCode === null && child.signalCode === null;
}

function startChildExitWait(child, timeoutMs) {
  if (!isRunning(child)) {
    return { promise: Promise.resolve(true), cancel() {} };
  }
  let settled = false;
  let timer;
  let onExit;
  let onError;
  let settleResolve;
  const cleanup = () => {
    clearTimeout(timer);
    if (onExit) child.off("exit", onExit);
    if (onError) child.off("error", onError);
  };
  const promise = new Promise((resolve, reject) => {
    settleResolve = resolve;
    onExit = () => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(true);
    };
    onError = (error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };
    child.once("exit", onExit);
    child.once("error", onError);
    timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(!isRunning(child));
    }, timeoutMs);
    timer.unref?.();
    if (!isRunning(child)) {
      onExit();
    }
  });
  void promise.catch(() => undefined);
  return {
    promise,
    cancel() {
      if (settled) return;
      settled = true;
      cleanup();
      settleResolve(false);
    },
  };
}

function sendChildSignal(child, signal, pid) {
  assertValidDaemonPid(pid);
  try {
    const signaled = child.kill(signal);
    if (!signaled && isRunning(child)) {
      return new Error(`Failed to send ${signal} to wgsextractd (pid=${pid})`);
    }
    return null;
  } catch (error) {
    if (error?.code === "ESRCH" && !isRunning(child)) {
      return null;
    }
    return error;
  }
}

// Stop daemon.child cleanly with a guarded PID and cleared/unreffed bounded exit waiters
// before calling daemon.close() (portDir cleanup only after confirmed process exit).
async function stopDaemon(daemon) {
  const child = daemon?.child;
  if (!child) {
    throw new RangeError("Refusing to stop wgsextractd without a child process handle");
  }
  const errors = [];
  if (isRunning(child)) {
    const pid = child.pid;
    assertValidDaemonPid(pid);

    const termWait = startChildExitWait(child, DAEMON_TERM_WAIT_MS);
    try {
      const termSignalError = sendChildSignal(child, "SIGTERM", pid);
      if (termSignalError) {
        errors.push(termSignalError);
        termWait.cancel();
      }
      try {
        await termWait.promise;
      } catch (error) {
        errors.push(error);
      }
    } finally {
      termWait.cancel();
    }

    if (isRunning(child)) {
      const killPid = child.pid;
      assertValidDaemonPid(killPid);
      const killWait = startChildExitWait(child, DAEMON_KILL_WAIT_MS);
      try {
        const killSignalError = sendChildSignal(child, "SIGKILL", killPid);
        if (killSignalError) {
          errors.push(killSignalError);
          killWait.cancel();
        }
        let exitedOnKill = false;
        try {
          exitedOnKill = await killWait.promise;
        } catch (error) {
          errors.push(error);
        }
        if (!killSignalError && !exitedOnKill && isRunning(child)) {
          errors.push(
            new Error(`wgsextractd (pid=${killPid}) did not exit within ${DAEMON_KILL_WAIT_MS}ms of SIGKILL`)
          );
        }
      } finally {
        killWait.cancel();
      }
    }
  }

  // Only invoke daemon.close() after confirmed process exit so wgsextractd-bin.mjs
  // cannot signal an unguarded PID or schedule its un-cleared 5s SIGKILL timeout.
  if (isRunning(child)) {
    if (errors.length === 0) {
      errors.push(
        new Error(`Refusing to call daemon.close() while wgsextractd (pid=${String(child.pid)}) is still running`)
      );
    }
  } else {
    try {
      await daemon.close();
    } catch (error) {
      errors.push(error);
    }
  }

  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) {
    throw new globalThis.AggregateError(errors, "Failed to stop wgsextractd cleanly");
  }
}

// Write valid manifest.json first, then Manifest.json with exclusive create so
// case-insensitive filesystems (macOS/Windows) keep valid manifest.json intact.
async function writePickedManifestFixture(fixture) {
  await writeFile(path.join(fixture, pickedManifest), pickedBundleManifestPayload);
  try {
    await writeFile(path.join(fixture, alternateManifest), "{}", { flag: "wx" });
  } catch (error) {
    if (error?.code !== "EEXIST") throw error;
  }
}

async function withPickerPage(fn) {
  const { repoRoot, webRoot, distRoot } = production;
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-browser-picker-"));
  let daemon;
  let context;
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    const realTemp = await realpath(temp);
    const home = path.join(realTemp, "home");
    const appSupportDir = appSupportDirectoryForFn(home, "picker-test");
    const settingsFile = path.join(appSupportDir, "settings.json");
    const bundleRoot = path.join(realTemp, "bundle");
    const workspaceDir = path.join(realTemp, "workspace");
    const jobsDir = path.join(workspaceDir, "server", "jobs");
    const fixture = path.join(realTemp, rootName);
    await runConcurrent(
      [
        mkdir(appSupportDir, { recursive: true }),
        mkdir(bundleRoot, { recursive: true }),
        mkdir(jobsDir, { recursive: true }),
        mkdir(fixture, { recursive: true }),
      ],
      "Picker fixture directory setup failed"
    );

    const outputPath = path.join(fixture, outputName);
    const configPath = path.join(workspaceDir, "config.toml");
    const jobRecord = {
      schema: "wgsextract.job/1",
      id: jobId,
      op: "fastq/fastqc",
      kind: "job",
      params: {},
      status: "succeeded",
      created: "2026-12-04T00:00:00+00:00",
      started: "2026-12-04T00:00:01+00:00",
      finished: "2026-12-04T00:00:02+00:00",
      exit_code: 0,
      result: {
        status: "ok",
        schema: "wgsextract.result/1",
        outputs: [{ path: outputPath, canonical_path: outputPath, exists: true }],
      },
    };

    await runConcurrent(
      [
        writeFile(settingsFile, JSON.stringify({ networkConsent: "deferred" })),
        writeFile(path.join(bundleRoot, "manifest.json"), manifestPayload),
        writePickedManifestFixture(fixture),
        writeFile(
          path.join(fixture, connectionConfig),
          'url = "http://127.0.0.1:8080/v1"\ntoken = "fixture-remote-connection-token-not-secret"\n'
        ),
        writeFile(outputPath, "<h1>Saved artifact</h1>"),
        writeFile(configPath, `server_allowed_paths = [${JSON.stringify(fixture)}]\n`),
        writeFile(path.join(jobsDir, `${jobId}.json`), JSON.stringify(jobRecord), { mode: 0o600 }),
        writeFile(path.join(jobsDir, `${jobId}.log`), fullLog, { mode: 0o600 }),
      ],
      "Picker fixture file writes failed"
    );

    daemon = await startWgsextractdFn({
      binary: daemonBinary,
      args: [
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--bundle",
        bundleRoot,
        "--workspace-dir",
        workspaceDir,
        "--config-file",
        configPath,
        "--app-support-dir",
        appSupportDir,
        "--app-settings-file",
        settingsFile,
        "--jobs-dir",
        jobsDir,
        "--native-jobs",
        "--native-library",
        "--viewer-files",
        "--allow",
        fixture,
        "--browse-allow",
        fixture,
        "--next-dir",
        path.join(distRoot, "next"),
        "--classic-web-dir",
        webRoot,
        "--classic-dist-dir",
        distRoot,
        "--resources-dir",
        path.join(repoRoot, "resources"),
      ],
      env: {
        ...process.env,
        HOME: home,
        USERPROFILE: home,
        LOCALAPPDATA: home,
        XDG_DATA_HOME: home,
        WGSEXTRACT_GUI_APP_DATA_NAME: "picker-test",
      },
    });

    const origin = new URL(daemon.url).origin;
    context = await sharedBrowser.newContext();
    await context.route(/^https?:\/\//, (route) => {
      if (new URL(route.request().url()).origin !== origin) return route.abort();
      return route.continue();
    });
    page = await context.newPage();
    page.setDefaultTimeout(10_000);
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    result = await fn({ page, origin: daemon.url, fixture });
  } catch (error) {
    primaryError = error;
    hasPrimaryError = true;
  } finally {
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    if (context) {
      try {
        await context.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    if (daemon) {
      try {
        await stopDaemon(daemon);
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    try {
      await rm(temp, { recursive: true, force: true });
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "Picker page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) throw new globalThis.AggregateError(teardownErrors, "Picker page teardown failed");
  return result;
}

describe("web-path-picker", { concurrency: SUITE_CONCURRENCY }, () => {
  const buildCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const buildScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      buildCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const buildPromise = buildProductionPicker(buildScope);
      const browserPromise = launchBrowser(browserScope);
      void buildPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [buildResult, browserResult] = await Promise.allSettled([buildPromise, browserPromise]);
      if (buildResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [buildResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "Picker suite setup failed");
      }
      production = buildResult.value;
      sharedBrowser = browserResult.value;
      const [{ startWgsextractd, ensureWgsextractd }, { appSupportDirectoryFor }] = await runConcurrent(
        [
          import(pathToFileURL(path.join(production.sourceAppRoot, "scripts/wgsextractd-bin.mjs")).href),
          import(pathToFileURL(path.join(production.sourceAppRoot, "scripts/offline-verification-settings.mjs")).href),
        ],
        "Picker daemon helper imports failed"
      );
      startWgsextractdFn = startWgsextractd;
      appSupportDirectoryForFn = appSupportDirectoryFor;
      daemonBinary = ensureWgsextractd();
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    // Close browser before removing the built picker assets.
    for (const cleanup of [...buildCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    production = undefined;
    sharedBrowser = undefined;
    startWgsextractdFn = undefined;
    appSupportDirectoryForFn = undefined;
    daemonBinary = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Picker suite teardown failed");
  });

  test("#2603: Classic loads a bundle chosen from the browser picker", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin }) => {
      await page.goto(`${origin}/classic/`, { waitUntil: "domcontentloaded" });
      await page.getByRole("button", { name: "Load Bundle...", exact: true }).click();
      const picker = page.getByRole("dialog", { name: "Choose Bundle" });
      await picker.getByRole("button", { name: rootName }).click();
      const manifest = picker.getByRole("button", { name: pickedManifest, exact: true });
      await manifest.waitFor();
      assert.equal(await picker.getByRole("button", { name: alternateManifest, exact: true }).count(), 0);
      const loaded = page.waitForResponse((response) => response.url().endsWith("/api/bundle/load") && response.ok());
      void loaded.catch(() => undefined);
      await manifest.click();
      const payload = await (await loaded).json();
      assert.equal(payload.manifest?.id, "picked-fixture");
    });
  });

  test("#2603: Classic Choose fills the originating file input", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin, fixture }) => {
      await page.goto(`${origin}/classic/`, { waitUntil: "domcontentloaded" });
      const input = page.getByRole("textbox", { name: "Input file", exact: true });
      assert.equal(await input.inputValue(), "");
      await page.getByRole("button", { name: "Choose...", exact: true }).click();
      const picker = page.getByRole("dialog", { name: "Choose Input file" });
      await picker.getByRole("button", { name: rootName }).click();
      await picker.getByRole("button", { name: connectionConfig }).click();
      const selected = path.join(fixture, connectionConfig);
      await page.waitForFunction((value) => document.getElementById("control-input-file")?.value === value, selected);
      assert.equal(await input.inputValue(), selected);
    });
  });

  test("#2603: Classic Viewer imports a TOML selected from the browser picker", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin }) => {
      await page.goto(`${origin}/viewer`, { waitUntil: "domcontentloaded" });
      await page.getByText("View files on a remote server", { exact: true }).click();
      const choose = page.getByRole("button", { name: "Choose remote server config.toml" });
      await choose.click();
      const picker = page.getByRole("dialog", { name: "Choose remote server config.toml" });
      await picker.getByRole("button", { name: rootName }).click();
      const toml = picker.getByRole("button", { name: connectionConfig });
      await toml.waitFor();
      assert.equal(await picker.getByRole("button", { name: pickedManifest }).count(), 0);
      await toml.click();
      const input = page.getByRole("textbox", { name: "Remote BAM, CRAM or bgzip VCF path" });
      await input.waitFor();
      await choose.click();
      const status = page.waitForResponse(
        (response) => response.url().endsWith("/api/viewer/remote/status") && response.ok()
      );
      void status.catch(() => undefined);
      await picker.getByRole("button", { name: "Cancel", exact: true }).click();
      await status;
      await input.waitFor();
    });
  });

  test("#3031: Classic Viewer can choose a server while the saved one is checked", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin }) => {
      const held = Promise.withResolvers();
      const checking = Promise.withResolvers();
      await page.route(
        "**/api/viewer/remote/status",
        async (route) => {
          checking.resolve();
          await held.promise;
          await route.fulfill({ json: {} });
        },
        { times: 1 }
      );
      await page.goto(`${origin}/viewer`, { waitUntil: "domcontentloaded" });
      await page.getByText("View files on a remote server", { exact: true }).click();
      await checking.promise;
      const choose = page.getByRole("button", { name: "Choose remote server config.toml" });
      assert.equal(await choose.isEnabled(), true, "the status check must not swallow a click on Choose");
      await choose.click();
      const picker = page.getByRole("dialog", { name: "Choose remote server config.toml" });
      await picker.getByRole("button", { name: rootName }).click();
      await picker.getByRole("button", { name: connectionConfig }).click();
      const input = page.getByRole("textbox", { name: "Remote BAM, CRAM or bgzip VCF path" });
      await input.waitFor();

      // The check started before the import, so its late "not connected" answer is out of date.
      const late = page.waitForEvent("requestfinished", (request) =>
        request.url().endsWith("/api/viewer/remote/status")
      );
      held.resolve();
      await late;
      await page.evaluate(() => new Promise((resolve) => globalThis.setTimeout(resolve, 0)));
      assert.equal(await input.isVisible(), true, "a late status answer must not hide the chosen server");
      assert.equal(await input.isEnabled(), true);
    });
  });

  test("#3039: Classic Viewer keeps Connect blocked during a saved server check", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin }) => {
      const saved = { id: "saved-server", destination: "https://fixture.invalid" };
      const checking = Promise.withResolvers();
      const status = Promise.withResolvers();
      let checks = 0;
      await page.route("**/api/viewer/remote/status", async (route) => {
        if (++checks > 1) {
          checking.resolve();
          await status.promise;
        }
        await route.fulfill({ json: saved });
      });
      await page.route("**/api/viewer/open", (route) => route.fulfill({ json: { problem: "trackUnsupported" } }));
      await page.route("**/api/viewer/remote/open", (route) => route.fulfill({ json: { cancelled: true } }));
      await page.addInitScript(() => {
        const fetch = globalThis.fetch;
        globalThis.__connects = 0;
        globalThis.fetch = (...args) => {
          if (String(args[0]).endsWith("/api/viewer/remote/open")) globalThis.__connects++;
          return fetch(...args);
        };
      });

      await page.goto(`${origin}/viewer`, { waitUntil: "domcontentloaded" });
      const remote = page.getByText("View files on a remote server", { exact: true });
      await remote.click();
      const connect = page.locator("[data-remote-form] button[type=submit]");
      await connect.waitFor();
      const form = page.locator("[data-remote-form]");
      await form.locator('[name="remote-path"]').fill("/data/fixture.bam");
      await form.locator('[name="remote-index"]').fill("/data/fixture.bam.bai");
      await form.locator('[name="remote-reference"]').fill("/data/reference.fa");
      await form.locator('[name="remote-locus"]').fill("chr1:1000-2000");
      await form.getByRole("checkbox").check();
      await remote.click();
      await remote.click();
      await checking.promise;

      const library = page.locator("form[data-library]");
      try {
        await library.locator('[name="library-path"]').fill("/fixture/local.bam");
        await library.locator("button[type=submit]").click();
        await page.locator("[data-viewer-status][role=alert]").waitFor();
        assert.equal(await connect.isDisabled(), true, "local completion must not unlock Connect");
        assert.equal(await page.locator("[data-remote-import]").isEnabled(), true);
        await form.dispatchEvent("submit", { cancelable: true });
        assert.equal(await page.evaluate(() => globalThis.__connects), 0);
      } finally {
        status.resolve();
      }

      await page.waitForFunction(() => !document.querySelector("[data-remote-form] button[type=submit]")?.disabled);
      await form.getByRole("checkbox").check();
      const opening = page.waitForRequest("**/api/viewer/remote/open");
      void opening.catch(() => undefined);
      await connect.click();
      assert.equal((await opening).postDataJSON().id, saved.id);
    });
  });

  test(
    "#2603: Next saves a browser-selected folder and filename without overwriting",
    { timeout: 45_000 },
    async () => {
      await withPickerPage(async ({ page, origin, fixture }) => {
        await page.goto(`${origin}/next/jobs/${jobId}`, { waitUntil: "domcontentloaded" });
        const row = page
          .getByRole("region", { name: "Files made" })
          .getByRole("listitem")
          .filter({ hasText: outputName });
        await row.getByLabel(`Actions for ${outputName}`).click();
        function nextBrowseResponse() {
          const response = page.waitForResponse((res) => new URL(res.url()).pathname === "/v1/browse" && res.ok());
          void response.catch(() => undefined);
          return response;
        }
        const roots = nextBrowseResponse();
        await row.getByRole("button", { name: "Save As…" }).click();
        assert.equal(new URL((await roots).url()).searchParams.get("files"), "all");
        const picker = page.getByRole("dialog");
        const folder = nextBrowseResponse();
        await picker.getByRole("button", { name: rootName }).click();
        assert.equal(new URL((await folder).url()).searchParams.get("files"), "all");
        const filename = picker.getByRole("textbox", { name: "File name" });
        const use = picker.getByRole("button", { name: "Use this file name" });
        await filename.waitFor();
        assert.equal(await filename.inputValue(), outputName);
        assert.equal(await picker.getByRole("button", { name: connectionConfig }).count(), 0);
        await use.click();
        await row.getByRole("alert").getByText("Choose a new file name: that path already exists.").waitFor();
        await row.getByLabel(`Actions for ${outputName}`).click();
        await row.getByRole("button", { name: "Save As…" }).click();
        await picker.getByRole("button", { name: rootName }).click();
        const newName = "saved-copy.html";
        await filename.fill(newName);
        const saved = page.waitForResponse((response) => response.url().endsWith("/save") && response.ok());
        void saved.catch(() => undefined);
        await use.click();
        await saved;
        assert.equal(await readFile(path.join(fixture, newName), "utf8"), "<h1>Saved artifact</h1>");
      });
    }
  );

  test("#2603: Next browser log actions download and Save As the full log", { timeout: 45_000 }, async () => {
    await withPickerPage(async ({ page, origin, fixture }) => {
      await page.goto(`${origin}/next/jobs/${jobId}`, { waitUntil: "domcontentloaded" });
      await page.getByText("Log", { exact: true }).click();
      const download = page.waitForEvent("download");
      void download.catch(() => undefined);
      await page.getByRole("button", { name: "Download full log" }).click();
      assert.equal((await download).suggestedFilename(), `${jobId}.log`);
      await page.getByLabel(`Actions for ${jobId}.log`).click();
      await page.getByRole("button", { name: "Save As…" }).click();
      const picker = page.getByRole("dialog");
      await picker.getByRole("button", { name: rootName }).click();
      const saved = page.waitForResponse((response) => response.url().endsWith(`/logs/${jobId}/save`) && response.ok());
      void saved.catch(() => undefined);
      await picker.getByRole("button", { name: "Use this file name" }).click();
      await saved;
      assert.equal(await readFile(path.join(fixture, `${jobId}.log`), "utf8"), fullLog);
    });
  });
});
