import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";
const output = fileURLToPath(new URL("../../../out/w4/", import.meta.url));

test("installation help asks the desktop again before opening a public URL", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const executablePath = existsSync(chromium.executablePath()) ? undefined : "/usr/bin/chromium";
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });
  await page.route("**/api/next/settings", (route) => route.fulfill({ json: {
    network: { consent: "accepted", mode: "full" },
  } }));
  await page.route("**/api/next/tools", (route) => route.fulfill({ status: 503 }));
  await page.route("**/api/docs/open", (route) => {
    assert.deepEqual(route.request().postDataJSON(), {
      url: "https://wgsextract.github.io/wgsextract-cli/installation.html",
    });
    return route.fulfill({ status: 403 });
  });
  await page.goto(`${url}/next/#install`);
  await page.getByRole("button", { name: "Tool installation instructions" }).click();
  await page.getByRole("status").filter({ hasText: "Public links are blocked" }).waitFor();
});

test("first-run setup keeps downloads off until consent and a separate explicit action", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });
  const network = { consent: "pending", mode: "automatic", detectedCost: "unknown", allowUpdateChecks: true };
  const calls = [];
  const outbound = [];
  let setup = "not_run";
  let ui = "classic";
  let colorTheme = "system";
  const { promise: finishInstall, resolve: allowInstallToFinish } = Promise.withResolvers();
  await page.route((target) => target.origin !== new URL(url).origin, (route) => {
    outbound.push(route.request().url());
    return route.abort();
  });
  await page.route(`${url}/v1/library`, (route) => route.fulfill({ status: 404 }));
  const passiveJobs = page.waitForRequest((request) =>
    new URL(request.url()).pathname === "/api/next/jobs");
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (pathname === "/api/next/jobs" && request.method() === "GET" && !searchParams.has("connect")) {
      return route.fulfill({ json: { jobs: [] } });
    }
    calls.push(pathname);
    if (pathname === "/api/next/settings") {
      return route.fulfill({ json: {
        network, setup, setupRevision: 7, setupSizeGB: 6, ui, colorTheme, appVersion: "9.8.7",
        workspace: "/fixtures/wgs-extract", bundleWorkspace: "/fixtures/app",
        path: "/fixtures/wgs-extract/config.toml", target: "/fixtures/wgs-extract/config.toml",
        values: { output_directory: "/fixtures/original ", temp_directory: "", keep_awake: false },
      } });
    }
    if (pathname === "/api/network-settings") {
      Object.assign(network, request.postDataJSON());
      if (network.consent === "deferred") network.allowUpdateChecks = false;
      return route.fulfill({ json: network });
    }
    if (pathname === "/api/next/setup/stream") {
      assert.deepEqual(request.postDataJSON(), { setupRevision: 7, allowLargeDownload: true });
      if (setup === "failed") {
        await finishInstall;
        setup = "ok";
      } else {
        setup = "failed";
      }
      return route.fulfill({ body: `${JSON.stringify({ type: "complete", result: { status: setup } })}\n` });
    }
    if (pathname === "/api/next/tools") return route.fulfill({ status: 503 });
    if (pathname === "/api/state/save") {
      ({ colorTheme } = request.postDataJSON().state);
      return route.fulfill({ json: {} });
    }
    if (pathname === "/api/ui-preference") {
      ({ ui } = request.postDataJSON());
      return route.fulfill({ json: { ui } });
    }
    if (pathname === "/api/next/settings/save") {
      const { path, target, values } = request.postDataJSON();
      assert.equal(path, "/fixtures/wgs-extract/config.toml");
      assert.equal(target, path);
      assert.deepEqual(values, { output_directory: "/fixtures/outputs", temp_directory: "/fixtures/work", keep_awake: true });
      return route.fulfill({ json: { values } });
    }
    return route.abort();
  });
  await page.goto(`${url}/next/`);
  await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();
  const snapshot = await passiveJobs;
  assert.equal(snapshot.method(), "GET");
  assert.equal(new URL(snapshot.url()).searchParams.has("connect"), false);
  assert.deepEqual(outbound, []);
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
  await Promise.all([page.waitForRequest("**/api/next/setup/stream"), install.click()]);
  await page.getByRole("link", { name: "Tools on this computer" }).click();
  await page.getByRole("alert").waitFor();
  await page.screenshot({ path: `${output}/install-dark.png` });
  await page.getByLabel("Color theme").selectOption("light");
  await page.screenshot({ path: `${output}/install-light.png` });
  await page.locator("main").getByRole("link", { name: "Settings" }).click();
  await page.getByText("You can open Classic after setup finishes.").waitFor();
  assert.equal(await page.locator("main a[href='/classic/']").count(), 0);
  allowInstallToFinish();
  await page.goto(`${url}/next/#setup`);
  await page.getByText("Setup is complete.").waitFor();
  await page.reload();
  await page.getByText("Setup is complete.").waitFor();
  await page.getByRole("link", { name: "Tools on this computer" }).click();
  await page.locator("main").getByRole("link", { name: "Settings" }).click();
  await page.getByRole("heading", { name: "Settings" }).waitFor();
  await page.screenshot({ path: `${output}/settings-light.png` });
  const save = page.getByRole("button", { name: "Save settings" });
  assert.equal(await save.isDisabled(), true);
  const outputField = page.getByRole("textbox", { name: /outputs/i });
  const tempField = page.getByRole("textbox", { name: /temporary work/i });
  const keepAwake = page.getByRole("checkbox", { name: /keep this computer awake/i });
  await outputField.fill("/fixtures/outputs");
  await tempField.fill("/fixtures/work");
  await keepAwake.check();
  await page.getByRole("combobox", { name: /interface on next launch/i }).selectOption("next");
  await page.waitForFunction(() => document.querySelector("#startup-ui")?.value === "next");
  await page.getByRole("combobox", { name: /network mode/i }).selectOption("off");
  await page.waitForFunction(() => document.querySelector("#network-mode")?.value === "off");
  assert.equal(await outputField.inputValue(), "/fixtures/outputs");
  assert.equal(await tempField.inputValue(), "/fixtures/work");
  assert.equal(await keepAwake.isChecked(), true);
  await save.click();
  await page.getByText("Settings saved.").waitFor();
  assert.equal(await save.isDisabled(), true);
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/settings-dark.png` });
  // #2009 review: the desktop origin changes every launch, so the theme must come back from the host.
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  assert.equal(colorTheme, "dark");
  await page.evaluate(() => globalThis.localStorage.clear());
  await page.reload();
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  assert.equal(await page.getByLabel("Color theme").inputValue(), "dark");
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgsextract-gui-show-about")));
  const about = page.getByRole("dialog", { name: "About WGS Extract" });
  await about.getByText("Version 9.8.7").waitFor();
  await about.getByRole("button", { name: "Done" }).click();
  await about.waitFor({ state: "detached" });
  assert.deepEqual(outbound, []);
});
