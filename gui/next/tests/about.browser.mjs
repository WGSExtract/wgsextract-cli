import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const repoURL = "https://github.com/WGSExtract/wgsextract-cli";

async function aboutPage(t, { settings = {}, docsStatus = 200, locale = "en-US" } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 }, locale });
  const outbound = [];
  const openedLinks = [];
  let currentDocsStatus = docsStatus;

  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.__copiedText = [];
    globalThis.__clipboardShouldFail = false;
    Object.defineProperty(globalThis.navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (text) => {
          if (globalThis.__clipboardShouldFail) throw new Error("Clipboard unavailable");
          globalThis.__copiedText.push(text);
        },
      },
    });
  });

  await page.route(/^https?:\/\//, (route) => {
    const requestURL = route.request().url();
    if (!requestURL.startsWith(`${url}/`)) {
      outbound.push(requestURL);
      return route.abort();
    }
    return route.continue();
  });

  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        workspace: "/fixtures/wgs-extract",
        bundleWorkspace: "/fixtures/app",
        path: "/fixtures/wgs-extract/config.toml",
        target: "/fixtures/wgs-extract/config.toml",
        values: { output_directory: "", temp_directory: "", keep_awake: false },
        network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
        appVersion: "0.14.0",
        bundleVersion: "0.14.0",
        cliVersion: "0.14.1",
        ...settings,
      },
    })
  );

  await page.route("**/api/docs/open", (route) => {
    const request = route.request();
    assert.equal(request.headers()["x-gfc-token"], "test-shell");
    const body = request.postDataJSON();
    openedLinks.push(body);
    return route.fulfill({
      status: currentDocsStatus,
      json: currentDocsStatus === 200 ? { ok: true } : { error: "External links are disabled." },
    });
  });

  return {
    page,
    url,
    outbound,
    openedLinks,
    setDocsStatus: (status) => {
      currentDocsStatus = status;
    },
  };
}

test("#2204: About dialog shows local app, bundle and CLI versions, copies them and consent-gates the project link", async (t) => {
  const { page, url, outbound, openedLinks, setDocsStatus } = await aboutPage(t, { docsStatus: 403 });
  await page.goto(`${url}/next/settings`);
  const aboutSection = page.getByRole("region", { name: "About" });
  await aboutSection.getByRole("button", { name: "Open About" }).click();

  const dialog = page.getByRole("dialog", { name: "About WGS Extract" });
  await dialog.waitFor();
  assert.deepEqual(openedLinks, [], "Opening About must never open the project link automatically");
  assert.deepEqual(outbound, [], "Versions must come from local sources only");

  const list = dialog.locator("dl.about-versions");
  await list.getByText("App version", { exact: true }).waitFor();
  await list.getByText("Bundle version", { exact: true }).waitFor();
  await list.getByText("CLI version", { exact: true }).waitFor();
  assert.deepEqual(await list.locator("dd").allTextContents(), ["0.14.0", "0.14.0", "0.14.1"]);

  // Copy versions copies bug-report block and announces success.
  await dialog.getByRole("button", { name: "Copy versions" }).click();
  await dialog.getByRole("status").filter({ hasText: "Versions copied." }).waitFor();
  assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
    "App version: 0.14.0\nBundle version: 0.14.0\nCLI version: 0.14.1",
  ]);

  // Clipboard failures are announced cleanly without crashing.
  await page.evaluate(() => {
    globalThis.__clipboardShouldFail = true;
  });
  await dialog.getByRole("button", { name: "Copy versions" }).click();
  await dialog.getByRole("alert").filter({ hasText: "Could not copy versions." }).waitFor();

  // Clicking the project link while external links are blocked shows Settings guidance and never opens externally.
  const repoButton = dialog.getByRole("button", { name: repoURL });
  await repoButton.click();
  assert.deepEqual(openedLinks, [{ url: repoURL }]);
  const blockedStatus = dialog
    .getByRole("status")
    .filter({ hasText: /Public links are blocked by your network preferences/ });
  await blockedStatus.waitFor();
  await blockedStatus.getByRole("link", { name: "Open Settings" }).click();
  await page.locator("dialog.about-dialog").waitFor({ state: "detached" });

  // Once network consent allows external links, clicking the project link calls /api/docs/open.
  setDocsStatus(200);
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgsextract-gui-show-about")));
  await dialog.waitFor();
  await dialog.getByRole("button", { name: repoURL }).click();
  assert.deepEqual(openedLinks, [{ url: repoURL }, { url: repoURL }]);
  assert.equal(
    await dialog
      .getByRole("status")
      .filter({ hasText: /Public links are blocked/ })
      .count(),
    0
  );
  await dialog.getByRole("button", { name: "Done" }).click();
  await page.locator("dialog.about-dialog").waitFor({ state: "detached" });
  assert.deepEqual(outbound, []);
});

test("#2204: About dialog shows localized labels and fallbacks when CLI version is unavailable", async (t) => {
  const { page, url, outbound } = await aboutPage(t, {
    locale: "de-DE",
    settings: {
      appVersion: "0.14.0",
      appVersionDev: true,
      bundleVersion: "0.14.0",
      cliVersion: undefined,
    },
  });
  await page.goto(`${url}/next/settings`);
  await page.locator('html[lang="de"]').waitFor();
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgsextract-gui-show-about")));

  const dialog = page.getByRole("dialog", { name: "Über WGS Extract" }); // locator-guard: dynamic — translation under test
  await dialog.waitFor();
  const list = dialog.locator("dl.about-versions");
  assert.deepEqual(await list.locator("dt").allTextContents(), ["App-Version", "Paketversion", "CLI-Version"]);
  assert.deepEqual(await list.locator("dd").allTextContents(), ["0.14.0 (Entwicklung)", "0.14.0", "Nicht verfügbar"]);
  await dialog.getByRole("button", { name: "Versionen kopieren" }).click(); // locator-guard: dynamic — translation under test
  await dialog.getByRole("status").filter({ hasText: "Versionen kopiert." }).waitFor();
  assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
    "App version: 0.14.0 (dev)\nBundle version: 0.14.0\nCLI version: unknown",
  ]);
  await assertMainFits(page);
  assert.deepEqual(outbound, []);
});
