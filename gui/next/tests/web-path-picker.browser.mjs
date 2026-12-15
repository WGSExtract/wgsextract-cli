import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { availableParallelism, tmpdir } from "node:os";
import path from "node:path";
import test, { after, before, describe } from "node:test";
import { pathToFileURL } from "node:url";
import { launchBrowser } from "./browser.mjs";
import { buildProductionPicker } from "./production-picker-build.mjs";

const SUITE_CONCURRENCY = Math.min(5, Math.max(2, availableParallelism()));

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

// Stop daemon.child cleanly with a cleared/unreffed fallback timer before daemon.close()
// so wgsextractd-bin.mjs does not leave an un-cleared 5s SIGKILL timeout keeping the process alive.
async function stopDaemon(daemon) {
  const child = daemon.child;
  try {
    if (child && child.exitCode === null && child.signalCode === null) {
      const exited = once(child, "exit").catch(() => undefined);
      let timer;
      try {
        child.kill("SIGTERM");
        await Promise.race([
          exited,
          new Promise((resolve) => {
            timer = setTimeout(() => {
              if (child.exitCode === null && child.signalCode === null) {
                try {
                  child.kill("SIGKILL");
                } catch {
                  // Process already exited.
                }
              }
              resolve();
            }, 5_000);
            timer.unref?.();
          }),
        ]);
      } finally {
        clearTimeout(timer);
      }
      if (child.exitCode === null && child.signalCode === null) {
        await exited;
      }
    }
  } finally {
    await daemon.close();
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
    await Promise.all([
      mkdir(appSupportDir, { recursive: true }),
      mkdir(bundleRoot, { recursive: true }),
      mkdir(jobsDir, { recursive: true }),
      mkdir(fixture, { recursive: true }),
    ]);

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

    await Promise.all([
      writeFile(settingsFile, JSON.stringify({ networkConsent: "deferred" })),
      writeFile(path.join(bundleRoot, "manifest.json"), manifestPayload),
      writeFile(path.join(fixture, pickedManifest), pickedBundleManifestPayload),
      writeFile(path.join(fixture, alternateManifest), "{}"),
      writeFile(
        path.join(fixture, connectionConfig),
        'url = "http://127.0.0.1:8080/v1"\ntoken = "fixture-remote-connection-token-not-secret"\n'
      ),
      writeFile(outputPath, "<h1>Saved artifact</h1>"),
      writeFile(configPath, `server_allowed_paths = [${JSON.stringify(fixture)}]\n`),
      writeFile(path.join(jobsDir, `${jobId}.json`), JSON.stringify(jobRecord), { mode: 0o600 }),
      writeFile(path.join(jobsDir, `${jobId}.log`), fullLog, { mode: 0o600 }),
    ]);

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
      const [{ startWgsextractd, ensureWgsextractd }, { appSupportDirectoryFor }] = await Promise.all([
        import(pathToFileURL(path.join(production.sourceAppRoot, "scripts/wgsextractd-bin.mjs")).href),
        import(pathToFileURL(path.join(production.sourceAppRoot, "scripts/offline-verification-settings.mjs")).href),
      ]);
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
