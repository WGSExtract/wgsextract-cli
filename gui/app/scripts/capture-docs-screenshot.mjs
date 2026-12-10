// Photographs an unpacked release of the desktop app for the user docs (gui/docs/readme-screenshot.png).
// pages.yml runs it for the newest published release; see docs/site_generation.md to run it by hand.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { chromium } from "playwright";

const { values } = parseArgs({
  options: {
    app: { type: "string" },
    out: { type: "string" },
    chromium: { type: "string" },
  },
});
if (!values.app || !values.out) {
  throw new Error("Usage: node gui/app/scripts/capture-docs-screenshot.mjs --app <unpacked>/usr/lib/WGSExtract --out FILE.png [--chromium PATH]");
}
const appRoot = path.resolve(values.app);
const serverRoot = path.join(appRoot, "app", "dist", "web", "src", "server");
const output = path.resolve(values.out);
const bundle = path.join(appRoot, "examples", "EmbeddedBundle");
// The server shows the version its launcher names, so take it from the package itself.
const tag = (await readFile(path.join(bundle, "scripts", "wgsextract-release-tag.txt"), "utf8")).trim();
if (!/^v\d+\.\d+\.\d+$/.test(tag)) throw new Error(`Unexpected release tag in the package: ${tag}`);
const version = tag.slice(1);

// A throwaway home, so the picture never shows (and the app never touches) this computer's own app data.
const scratch = await mkdtemp(path.join(tmpdir(), "wgse-docs-screenshot-"));
const home = path.join(scratch, "home");
const portFile = path.join(scratch, "server-port");
Object.assign(process.env, {
  HOME: home,
  USERPROFILE: home,
  LOCALAPPDATA: home,
  XDG_DATA_HOME: home,
  XDG_CONFIG_HOME: path.join(home, ".config"),
  WGSEXTRACT_GUI_APP_DATA_NAME: "docs-screenshot",
  WGSEXTRACT_GUI_APPLICATION_VERSION: version,
  WGSEXTRACT_GUI_AUTO_RUN_SETUP: "0",
});

async function serverAddress(server) {
  for (let attempt = 0; attempt < 600; attempt++) {
    if (server.exitCode !== null) throw new Error(`The app's server stopped with exit code ${server.exitCode}.`);
    const port = Number(await readFile(portFile, "utf8").catch(() => ""));
    if (port > 0) return `http://127.0.0.1:${port}`;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error("The app's server did not report its port within 30 seconds.");
}

let browser;
let server;
let serverStopped;
try {
  const { appSettingsPath } = await import(pathToFileURL(path.join(serverRoot, "workspace-location.js")).href);
  await mkdir(path.dirname(appSettingsPath()), { recursive: true });
  await writeFile(appSettingsPath(), '{"networkConsent":"deferred"}\n');

  browser = await chromium.launch({ executablePath: values.chromium });
  server = spawn(
    process.execPath,
    [path.join(serverRoot, "main.js"), "--port", "0", "--bundle", bundle],
    { env: { ...process.env, GFC_PORT_FILE: portFile }, stdio: "inherit" },
  );
  serverStopped = once(server, "exit");
  const base = await serverAddress(server);

  const page = await browser.newPage({
    viewport: { width: 1165, height: 860 },
    deviceScaleFactor: 2,
    colorScheme: "dark",
    reducedMotion: "reduce",
    locale: "en-US",
  });
  page.setDefaultTimeout(30_000);
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === base ? route.continue() : route.abort());
  // Show the app as it looks once Setup has finished, without downloading the tools Setup installs.
  await page.route("**/api/manifest", async (route) => {
    const response = await route.fetch();
    const manifest = await response.json();
    manifest.autoRunSetup = false;
    manifest.bundleState = { ...manifest.bundleState, setupRun: { status: "ok", results: [] } };
    await route.fulfill({ response, json: manifest });
  });
  await page.goto(base);
  await page.getByText(`Version ${version}`, { exact: true }).waitFor();
  const input = page.getByRole("main").getByRole("textbox", { name: /BAM\/CRAM/ }).first();
  await input.fill("/genomes/sample.hg38.cram");
  await input.press("Tab");
  // The sample path is accepted once no visible action still asks for it.
  await page.waitForFunction(() => !document.querySelector("main")?.innerText.includes("Missing: BAM/CRAM"));
  await page.waitForLoadState("networkidle");
  await page.evaluate(async () => {
    document.activeElement?.blur();
    await document.fonts.ready;
  });
  await mkdir(path.dirname(output), { recursive: true });
  await page.screenshot({
    path: output,
    animations: "disabled",
    // The CLI that Setup installs is missing here, so the page would still ask for Setup.
    style: "[data-page-setup-required] { display: none !important; }",
  });
  console.log(`Saved the ${tag} screenshot to ${output}`);
} finally {
  await browser?.close();
  if (server && server.exitCode === null) {
    server.kill();
    await serverStopped;
  }
  await rm(scratch, { recursive: true, force: true, maxRetries: 5 });
}
