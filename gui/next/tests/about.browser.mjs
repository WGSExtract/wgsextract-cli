import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const repoURL = "https://github.com/WGSExtract/wgsextract-cli";

let sharedUrl;
let sharedBrowser;

async function withAboutPage({ settings = {}, docsStatus = 200, locale = "en-US" } = {}, fn) {
  const url = sharedUrl;
  const origin = new URL(url).origin;
  const context = await sharedBrowser.newContext({ viewport: { width: 1200, height: 800 }, locale });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    const outbound = [];
    const openedLinks = [];
    let currentDocsStatus = docsStatus;

    await context.route(/^https?:\/\//, (route) => {
      const requestURL = route.request().url();
      if (new URL(requestURL).origin !== origin) {
        outbound.push(requestURL);
        return route.abort();
      }
      return route.continue();
    });

    page = await context.newPage();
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

    result = await fn({
      page,
      url,
      outbound,
      openedLinks,
      setDocsStatus: (status) => {
        currentDocsStatus = status;
      },
    });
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
    try {
      await context.close();
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "About page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) throw new globalThis.AggregateError(teardownErrors, "About page teardown failed");
  return result;
}

describe("about", { concurrency: 2 }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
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
      const previewPromise = startPreview(previewScope);
      const browserPromise = launchBrowser(browserScope);
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "About suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    // Close browser before stopping preview so in-flight contexts settle cleanly.
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "About suite teardown failed");
  });

  test("#2204/#2652: About section inline in Settings shows versions, computer name, copies versions and opens static project link on click", async () => {
    await withAboutPage(
      { docsStatus: 200, settings: { hostName: "Lab desktop" } },
      async ({ page, url, outbound, openedLinks }) => {
        await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
        const aboutSection = page.getByRole("region", { name: "About" });
        await aboutSection.waitFor();
        assert.equal(await aboutSection.getByRole("button", { name: "Open About" }).count(), 0);
        assert.deepEqual(openedLinks, [], "Viewing About must never open the project link automatically");
        assert.deepEqual(outbound, [], "Versions must come from local sources only");

        const list = aboutSection.locator("dl.about-versions");
        await list.getByText("App version", { exact: true }).waitFor();
        await list.getByText("Bundle version", { exact: true }).waitFor();
        await list.getByText("CLI version", { exact: true }).waitFor();
        await list.getByText("Computer name", { exact: true }).waitFor();
        assert.deepEqual(await list.locator("dd").allTextContents(), ["0.14.0", "0.14.0", "0.14.1", "Lab desktop"]);

        // Copy versions copies bug-report block and announces success.
        await aboutSection.getByRole("button", { name: "Copy versions" }).click();
        await aboutSection.getByRole("status").filter({ hasText: "Versions copied." }).waitFor();
        assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
          "App version: 0.14.0\nBundle version: 0.14.0\nCLI version: 0.14.1",
        ]);

        // Clipboard failures are announced cleanly without crashing.
        await page.evaluate(() => {
          globalThis.__clipboardShouldFail = true;
        });
        await aboutSection.getByRole("button", { name: "Copy versions" }).click();
        await aboutSection.getByRole("alert").filter({ hasText: "Could not copy versions." }).waitFor();

        // Static repository button renders without an eager external href, ignores synthetic clicks,
        // and calls /api/docs/open on a trusted user click without CLI network blocking.
        const repoButton = aboutSection.getByRole("button", { name: repoURL });
        assert.equal(await repoButton.getAttribute("href"), null);
        await repoButton.evaluate((element) => element.click());
        assert.deepEqual(openedLinks, [], "Synthetic click must not open external links");
        await repoButton.click();
        assert.deepEqual(openedLinks, [{ url: repoURL }]);
        assert.equal(
          await aboutSection
            .getByRole("status")
            .filter({ hasText: /Public links are blocked/ })
            .count(),
          0
        );
        assert.deepEqual(outbound, []);
      }
    );
  });

  test("#2204: About dialog shows localized labels and fallbacks when CLI version is unavailable", async () => {
    await withAboutPage(
      {
        locale: "de-DE",
        settings: {
          appVersion: "0.14.0",
          appVersionDev: true,
          bundleVersion: "0.14.0",
          cliVersion: undefined,
        },
      },
      async ({ page, url, outbound }) => {
        await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
        await page.locator('html[lang="de"]').waitFor();
        await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgsextract-gui-show-about")));

        const dialog = page.getByRole("dialog", { name: "Über WGS Extract" }); // locator-guard: dynamic — translation under test
        await dialog.waitFor();
        const list = dialog.locator("dl.about-versions");
        assert.deepEqual(await list.locator("dt").allTextContents(), ["App-Version", "Paketversion", "CLI-Version"]);
        assert.deepEqual(await list.locator("dd").allTextContents(), [
          "0.14.0 (Entwicklung)",
          "0.14.0",
          "Nicht verfügbar",
        ]);
        await dialog.getByRole("button", { name: "Versionen kopieren" }).click(); // locator-guard: dynamic — translation under test
        await dialog.getByRole("status").filter({ hasText: "Versionen kopiert." }).waitFor();
        assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
          "App version: 0.14.0 (dev)\nBundle version: 0.14.0\nCLI version: unknown",
        ]);
        await assertMainFits(page);
        assert.deepEqual(outbound, []);
      }
    );
  });
});
