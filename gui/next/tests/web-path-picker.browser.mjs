import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { before } from "node:test";
import { pathToFileURL } from "node:url";
import { launchBrowser } from "./browser.mjs";
import { buildProductionPicker } from "./production-picker-build.mjs";

let production;
before(async (t) => {
  production = await buildProductionPicker(t);
});

const outputName = "fixture.html";
const pickedManifest = "manifest.json";
const alternateManifest = "Manifest.json";
const connectionConfig = "config.toml";
const rootName = "picker-fixtures";
const jobId = "20261204-000000-000001";
const fullLog = "Complete job log\nSecond line\n";

async function pickerPage(t) {
  const { sourceAppRoot, repoRoot, webRoot, distRoot } = production;
  const { startWgsextractd } = await import(
    pathToFileURL(path.join(sourceAppRoot, "scripts/wgsextractd-bin.mjs")).href
  );
  const { appSupportDirectoryFor } = await import(
    pathToFileURL(path.join(sourceAppRoot, "scripts/offline-verification-settings.mjs")).href
  );
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-browser-picker-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const realTemp = await realpath(temp);

  const home = path.join(realTemp, "home");
  const appSupportDir = appSupportDirectoryFor(home, "picker-test");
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
  await writeFile(settingsFile, JSON.stringify({ networkConsent: "deferred" }));

  const manifest = {
    id: "wgs-extract",
    displayName: "Picker fixture",
    summary: "Browser picker test",
    pages: [
      {
        id: "main",
        title: "Main",
        summary: "Fixture page",
        sections: [
          { id: "main", controls: [{ kind: "path", id: "input-file", label: "Input file", pathType: "file" }] },
        ],
      },
    ],
  };
  await writeFile(path.join(bundleRoot, "manifest.json"), JSON.stringify(manifest));

  const pickedBundleManifest = {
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
  };
  await writeFile(path.join(fixture, pickedManifest), JSON.stringify(pickedBundleManifest));
  await writeFile(path.join(fixture, alternateManifest), "{}");
  await writeFile(
    path.join(fixture, connectionConfig),
    'url = "http://127.0.0.1:8080/v1"\ntoken = "fixture-remote-connection-token-not-secret"\n'
  );
  const outputPath = path.join(fixture, outputName);
  await writeFile(outputPath, "<h1>Saved artifact</h1>");

  const configPath = path.join(workspaceDir, "config.toml");
  await writeFile(configPath, `server_allowed_paths = [${JSON.stringify(fixture)}]\n`);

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
  await writeFile(path.join(jobsDir, `${jobId}.json`), JSON.stringify(jobRecord), { mode: 0o600 });
  await writeFile(path.join(jobsDir, `${jobId}.log`), fullLog, { mode: 0o600 });

  const daemon = await startWgsextractd({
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
  t.after(() => daemon.close());

  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
  );
  return { page, origin: daemon.url, fixture };
}

test("#2603: Classic loads a bundle chosen from the browser picker", { timeout: 45_000 }, async (t) => {
  const { page, origin } = await pickerPage(t);
  await page.goto(`${origin}/classic/`);
  await page.getByRole("button", { name: "Load Bundle...", exact: true }).click();
  const picker = page.getByRole("dialog", { name: "Choose Bundle" });
  await picker.getByRole("button", { name: rootName }).click();
  const manifest = picker.getByRole("button", { name: pickedManifest, exact: true });
  await manifest.waitFor();
  assert.equal(await picker.getByRole("button", { name: alternateManifest, exact: true }).count(), 0);
  const loaded = page.waitForResponse((response) => response.url().endsWith("/api/bundle/load") && response.ok());
  await manifest.click();
  const payload = await (await loaded).json();
  assert.equal(payload.manifest?.id, "picked-fixture");
});

test("#2603: Classic Choose fills the originating file input", { timeout: 45_000 }, async (t) => {
  const { page, origin, fixture } = await pickerPage(t);
  await page.goto(`${origin}/classic/`);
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

test("#2603: Classic Viewer imports a TOML selected from the browser picker", { timeout: 45_000 }, async (t) => {
  const { page, origin } = await pickerPage(t);
  await page.goto(`${origin}/viewer`);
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
  await picker.getByRole("button", { name: "Cancel", exact: true }).click();
  await status;
  await input.waitFor();
});

test("#2603: Next saves a browser-selected folder and filename without overwriting", { timeout: 45_000 }, async (t) => {
  const { page, origin, fixture } = await pickerPage(t);
  await page.goto(`${origin}/next/jobs/${jobId}`);
  const row = page.getByRole("region", { name: "Files made" }).getByRole("listitem").filter({ hasText: outputName });
  await row.getByLabel(`Actions for ${outputName}`).click();
  function nextBrowseResponse() {
    return page.waitForResponse((response) => new URL(response.url()).pathname === "/v1/browse" && response.ok());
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
  await use.click();
  await saved;
  assert.equal(await readFile(path.join(fixture, newName), "utf8"), "<h1>Saved artifact</h1>");
});

test("#2603: Next browser log actions download and Save As the full log", { timeout: 45_000 }, async (t) => {
  const { page, origin, fixture } = await pickerPage(t);
  await page.goto(`${origin}/next/jobs/${jobId}`);
  await page.getByText("Log", { exact: true }).click();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download full log" }).click();
  assert.equal((await download).suggestedFilename(), `${jobId}.log`);
  await page.getByLabel(`Actions for ${jobId}.log`).click();
  await page.getByRole("button", { name: "Save As…" }).click();
  const picker = page.getByRole("dialog");
  await picker.getByRole("button", { name: rootName }).click();
  const saved = page.waitForResponse((response) => response.url().endsWith(`/logs/${jobId}/save`) && response.ok());
  await picker.getByRole("button", { name: "Use this file name" }).click();
  await saved;
  assert.equal(await readFile(path.join(fixture, `${jobId}.log`), "utf8"), fullLog);
});
