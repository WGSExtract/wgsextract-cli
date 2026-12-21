import { mkdir } from "node:fs/promises";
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
      { docsStatus: 200, settings: { hostName: "Lab desktop", daemonVersion: "abc123" } },
      async ({ page, url, outbound, openedLinks }) => {
        await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
        const aboutSection = page.getByRole("region", { name: "About" });
        await aboutSection.waitFor();
        assert.equal(await aboutSection.getByRole("button", { name: "Open About" }).count(), 0);
        assert.deepEqual(openedLinks, [], "Viewing About must never open the project link automatically");
        assert.deepEqual(outbound, [], "Versions must come from local sources only");

        await aboutSection.getByText("WGS Extract 0.14.0", { exact: true }).waitFor();
        const details = aboutSection.locator("details.version-details");
        assert.equal(await details.getAttribute("open"), null);
        assert.equal(await aboutSection.getByText("Lab desktop", { exact: true }).isVisible(), false);
        await aboutSection
          .getByText(
            "Free, open-source software under the GPL-3.0-or-later licence. The desktop interface code is also available under the MIT licence.",
            { exact: true }
          )
          .waitFor();
        for (const name of ["GPL-3.0-or-later", "MIT", "Notices"]) {
          const link = aboutSection.getByRole("link", { name, exact: true });
          assert.match(await link.getAttribute("href"), /^#/);
          await link.click();
          const target = await link.getAttribute("href");
          const licence = page.locator(`[id="${target.slice(1)}"]`);
          assert.equal(await licence.getAttribute("open"), "");
          const content = await licence.locator("pre").textContent();
          if (name === "GPL-3.0-or-later") assert.match(content, /GNU GENERAL PUBLIC LICENSE/);
          if (name === "MIT") assert.match(content, /Permission is hereby granted, free of charge/);
          if (name === "Notices") assert.match(content, /WGS Extract lineage/);
          await licence.locator("summary").click();
        }
        await mkdir(new URL("../../../out/2912/", import.meta.url), { recursive: true });
        await details.locator("summary").click();
        const list = aboutSection.locator("dl.about-versions");
        await list.getByText("App shell", { exact: true }).waitFor();
        await list.getByText("Background service", { exact: true }).waitFor();
        await list.getByText("Command line", { exact: true }).waitFor();
        await list.getByText("Computer name", { exact: true }).waitFor();
        assert.deepEqual(await list.locator("dd").allTextContents(), ["0.14.0", "abc123", "0.14.1", "Lab desktop"]);

        // Copy versions copies bug-report block and announces success.
        await aboutSection.getByRole("button", { name: "Copy versions" }).click();
        await aboutSection.getByRole("status").filter({ hasText: "Versions copied." }).waitFor();
        assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
          "WGS Extract 0.14.0\nApp shell: 0.14.0\nBackground service: abc123\nCommand line: 0.14.1\nComputer name: Lab desktop",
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

  for (const width of [1440, 390]) {
    for (const colorScheme of ["light", "dark"]) {
      test(`#2907: About fits ${width}px in ${colorScheme} with offline licences`, async () => {
        await withAboutPage(
          {
            settings: {
              bundleVersion: "0.17.2",
              appVersion: "0.17.2",
              daemonVersion: "abc123",
              cliVersion: "0.17.2",
              hostName: "Lab desktop",
            },
          },
          async ({ page, url, outbound }) => {
            await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
            await page.emulateMedia({ colorScheme });
            await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
            await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, colorScheme);
            const about = page.getByRole("region", { name: "About", exact: true });
            await about.getByText("WGS Extract 0.17.2", { exact: true }).waitFor();
            const details = about.locator("details.version-details");
            assert.equal(await details.getAttribute("open"), null);
            await about.scrollIntoViewIfNeeded();
            await assertMainFits(page);
            const output = new URL("../../../out/2912/", import.meta.url);
            await mkdir(output, { recursive: true });
            await page.screenshot({ path: new URL(`about-${colorScheme}-${width}.png`, output).pathname });
            await details.locator("summary").click();
            await about.getByText("Lab desktop", { exact: true }).waitFor();
            await assertMainFits(page);
            await about.scrollIntoViewIfNeeded();
            await page.screenshot({ path: new URL(`about-${colorScheme}-${width}-details.png`, output).pathname });
            assert.deepEqual(outbound, []);
          }
        );
      });
    }
  }

  test("#2204: About dialog shows localized labels and hides unavailable command-line versions", async () => {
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
        await dialog.locator("details.version-details > summary").click();
        const list = dialog.locator("dl.about-versions");
        assert.deepEqual(await list.locator("dt").allTextContents(), ["App-Oberfläche"]);
        assert.deepEqual(await list.locator("dd").allTextContents(), ["0.14.0 (Entwicklung)"]);
        await dialog.getByRole("button", { name: "Versionen kopieren" }).click(); // locator-guard: dynamic — translation under test
        await dialog.getByRole("status").filter({ hasText: "Versionen kopiert." }).waitFor();
        assert.deepEqual(await page.evaluate(() => globalThis.__copiedText), [
          "WGS Extract 0.14.0\nApp shell: 0.14.0 (dev)",
        ]);
        await assertMainFits(page);
        assert.deepEqual(outbound, []);
      }
    );
  });
});
