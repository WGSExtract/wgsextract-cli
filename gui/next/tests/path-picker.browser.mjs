import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { dataEnvironment } from "../../app/tests/workspace-fixture.mjs";
import { launchBrowser } from "./browser.mjs";

const app = fileURLToPath(new URL("../../app/", import.meta.url));
// These tests exercise the production Node bridge, rather than the Vite mock.
for (const script of ["build", "build:next"]) {
  const args = ["--prefix", app, "run", script];
  if (process.platform === "win32") execFileSync("cmd.exe", ["/d", "/s", "/c", "npm", ...args]);
  else execFileSync("npm", args);
}
const { createRequestHandler } = await import("../../app/dist/web/src/server/routes.js");
const { loadLocalizedBundle } = await import("../../app/dist/web/src/server/bundle-loader.js");
const { takeNativePickerEndpoint } = await import("../../app/dist/web/src/server/path-picker.js");
const { appSettingsPath } = await import("../../app/dist/web/src/server/workspace-location.js");

async function listen(t, handler) {
  const server = createServer(handler);
  t.after(
    () =>
      new Promise((resolve) => {
        server.close(resolve);
        server.closeAllConnections();
      })
  );
  await once(server.listen(0, "127.0.0.1"), "listening");
  return `http://127.0.0.1:${server.address().port}`;
}

const apiToken = "browser-picker-fixture-token-not-secret";
const outputName = "fixture.html";
const pickedManifest = "manifest.json";
const connectionConfig = "config.toml";
const rootName = "picker-fixtures";
const jobId = "saved-qc";
const fullLog = "Complete job log\nSecond line\n";

async function pickerPage(t) {
  // Use the browser server without a launcher endpoint, exercising the same branch on macOS CI.
  const descriptor = Object.getOwnPropertyDescriptor(process, "platform");
  if (process.platform === "darwin") {
    Object.defineProperty(process, "platform", { ...descriptor, value: "linux" });
    t.after(() => Object.defineProperty(process, "platform", descriptor));
  }
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-browser-picker-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  for (const [key, value] of Object.entries(dataEnvironment(temp))) {
    const old = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (old === undefined) delete process.env[key];
      else process.env[key] = old;
    });
  }
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), JSON.stringify({ networkConsent: "deferred" }));

  const bundleRoot = path.join(temp, "bundle");
  const fixture = path.join(await realpath(temp), rootName);
  await Promise.all([mkdir(bundleRoot), mkdir(fixture)]);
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
  await writeFile(path.join(fixture, pickedManifest), "{}");
  await writeFile(
    path.join(fixture, connectionConfig),
    'url = "http://127.0.0.1:8080/v1"\ntoken = "fixture-remote-connection-token-not-secret"\n'
  );
  await writeFile(path.join(fixture, outputName), "<h1>Saved artifact</h1>");
  const root = createHash("sha256").update(fixture).digest("hex");
  const job = {
    id: jobId,
    op: "fastq/fastqc",
    status: "succeeded",
    created: "2026-12-04",
    result: { outputs: [{ path: path.join(fixture, outputName), exists: true }] },
  };
  const cli = await listen(t, (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const entry = (name, kind = "file") => ({ name, root, kind, path: kind === "directory" ? "" : name });
    const send = (payload, status = 200) =>
      response.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(payload));
    if (url.pathname === "/v1") return send({ allowed_paths: [fixture] });
    if (url.pathname === "/v1/browse") {
      const folder = url.searchParams.get("root");
      if (!folder) return send({ entries: [entry(rootName, "directory")], truncated: false });
      if (folder !== root || url.searchParams.get("path")) return send({}, 403);
      return send({
        entries:
          url.searchParams.get("files") === "all"
            ? [pickedManifest, connectionConfig, outputName].map((name) => entry(name))
            : [],
        truncated: false,
      });
    }
    if (url.pathname === "/v1/library") return send({ people: [], unassigned: [] });
    if (url.pathname === "/v1/jobs") return send({ jobs: [job] });
    if (url.pathname === `/v1/jobs/${jobId}`) return send(job);
    if (url.pathname === `/v1/jobs/${jobId}/log`) {
      const raw = url.searchParams.get("raw") === "1";
      return response
        .writeHead(200, { "content-type": raw ? "application/octet-stream" : "text/plain" })
        .end(raw ? fullLog : "Second line\n");
    }
    return send({}, 404);
  });
  const repoRoot = path.dirname(app);
  const load = (locale) => loadLocalizedBundle(locale, repoRoot, bundleRoot, bundleRoot);
  const loaded = await load("en");
  const address = { url: `${cli}/v1`, token: "mock-cli-token" };
  const bundleLoads = [];
  const handle = createRequestHandler({
    ...loaded,
    apiToken,
    repoRoot,
    bundleRoot,
    maxBodyBytes: 1_048_576,
    distRoot: path.join(app, "dist"),
    webRoot: path.join(app, "web"),
    jobServer: { address: async () => address, activeAddress: () => address },
    nativePicker: takeNativePickerEndpoint(apiToken, {}),
    dynamicActions: new Map(),
    localizedBundleLoader: { load },
    remoteViewerConfigFile: path.join(temp, "viewer", "config.toml"),
    loadBundle: async (chosen) => {
      bundleLoads.push(chosen);
      return { sourceRootPath: chosen, bundleRootPath: bundleRoot };
    },
  });
  const origin = await listen(t, handle);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  page.setDefaultTimeout(10_000);
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
  );
  return { page, origin, fixture, bundleLoads };
}

test("#2603: Classic loads a bundle chosen from the browser picker", { timeout: 45_000 }, async (t) => {
  const { page, origin, fixture, bundleLoads } = await pickerPage(t);
  await page.goto(`${origin}/classic/`);
  await page.getByRole("button", { name: "Load Bundle...", exact: true }).click();
  const picker = page.getByRole("dialog", { name: "Choose Bundle" });
  await picker.getByRole("button", { name: rootName }).click();
  const loaded = page.waitForResponse((response) => response.url().endsWith("/api/bundle/load") && response.ok());
  await picker.getByRole("button", { name: pickedManifest }).click();
  await loaded;
  assert.deepEqual(bundleLoads, [path.join(fixture, pickedManifest)]);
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
