import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { build, preview } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const output = fileURLToPath(new URL("../../../out/w4/", import.meta.url));

test("first-run setup keeps downloads off until consent and a separate explicit action", { timeout: 45_000 }, async (t) => {
  const buildOptions = { outDir: `${output}/preview-settings`, emptyOutDir: true };
  await build({ root, build: buildOptions, logLevel: "error" });
  const server = await preview({ root, build: buildOptions, preview: { host: "127.0.0.1", port: 0 }, logLevel: "error" });
  t.after(() => new Promise((resolve) => server.httpServer.close(resolve)));
  const { port } = server.httpServer.address();
  const url = `http://127.0.0.1:${port}`;
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const network = { consent: "pending", mode: "automatic", detectedCost: "unknown", allowUpdateChecks: true };
  const calls = [];
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    calls.push(pathname);
    if (pathname === "/api/next/settings") {
      return route.fulfill({ json: {
        network, setup: "not_run", setupRevision: 7, setupSizeGB: 6, ui: "classic",
        workspace: "/fixtures/wgs-extract", bundleWorkspace: "/fixtures/app", path: "/fixtures/wgs-extract/config.toml",
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      } });
    }
    if (pathname === "/api/network-settings") {
      Object.assign(network, request.postDataJSON());
      if (network.consent === "deferred") network.allowUpdateChecks = false;
      return route.fulfill({ json: network });
    }
    if (pathname === "/api/next/setup/stream") {
      assert.deepEqual(request.postDataJSON(), { setupRevision: 7, allowLargeDownload: true });
      return route.fulfill({ body: '{"type":"complete","result":{"status":"failed"}}\n' });
    }
    if (pathname === "/api/next/tools") return route.fulfill({ status: 503 });
    if (pathname === "/api/next/settings/save") {
      assert.deepEqual(request.postDataJSON(), { path: "/fixtures/wgs-extract/config.toml", values: { output_directory: "/fixtures/outputs" } });
      return route.fulfill({ json: { keyCount: 1 } });
    }
    return route.abort();
  });
  await page.goto(`${url}/next/`);
  await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();
  const install = page.getByRole("button", { name: "Install runtime and reference data" });
  assert.equal(await install.isDisabled(), true);
  assert.deepEqual(calls, ["/api/next/settings"]);
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/setup-light.png` });
  await page.getByRole("button", { name: "Not now" }).click();
  await page.getByRole("combobox", { name: "Network mode" }).waitFor();
  assert.equal(await page.getByRole("checkbox", { name: /allow update checks/i }).isChecked(), false);
  assert.deepEqual(calls, ["/api/next/settings", "/api/network-settings"]);
  await install.click();
  await page.getByRole("alert").waitFor();
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/setup-dark.png` });
  await page.getByRole("link", { name: "Tools on this computer" }).click();
  await page.getByRole("alert").waitFor();
  await page.screenshot({ path: `${output}/install-dark.png` });
  await page.getByLabel("Color theme").selectOption("light");
  await page.screenshot({ path: `${output}/install-light.png` });
  await page.locator("main").getByRole("link", { name: "Settings" }).click();
  await page.getByRole("heading", { name: "Settings" }).waitFor();
  await page.screenshot({ path: `${output}/settings-light.png` });
  const outputField = page.getByRole("textbox", { name: /outputs/i });
  await outputField.fill("/fixtures/outputs");
  await page.getByRole("combobox", { name: /network mode/i }).selectOption("off");
  await page.waitForFunction(() => document.querySelector("#network-mode")?.value === "off");
  assert.equal(await outputField.inputValue(), "/fixtures/outputs");
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.getByText("Settings saved.").waitFor();
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/settings-dark.png` });
});
