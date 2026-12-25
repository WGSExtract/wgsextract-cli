import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { mkdir, readFile } from "node:fs/promises";
import { availableParallelism } from "node:os";
import { fileURLToPath } from "node:url";
import test, { after, before, describe } from "node:test";
import { assertMainFits, HEALTH_ACKNOWLEDGED_KEY, HEALTH_CONSENT_VERSION, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/p6-settings/browser/", import.meta.url));
const parityOutput = fileURLToPath(new URL("../../../out/1993-setup/browser/", import.meta.url));
const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;

async function openPage(t, options = {}, { acknowledgeHealthTasks = true } = {}) {
  const context = await sharedBrowser.newContext(options);
  let page;
  t.after(async () => {
    const errors = [];
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        errors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      errors.push(error);
    }
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new AggregateError(errors, "Settings page teardown failed");
  });
  if (acknowledgeHealthTasks) {
    await context.addInitScript(
      ([key, version]) => globalThis.localStorage.setItem(key, version),
      [HEALTH_ACKNOWLEDGED_KEY, HEALTH_CONSENT_VERSION]
    );
  }
  page = await context.newPage();
  return page;
}

async function waitForApiResponse(page, url, pathname, trigger) {
  const origin = new URL(url).origin;
  const response = page.waitForResponse((candidate) => {
    const parsed = new URL(candidate.url());
    return parsed.origin === origin && parsed.pathname === pathname;
  });
  response.catch(() => {});
  await trigger();
  return await response;
}

async function pauseClockNow(page) {
  let leadMs = 250;
  while (true) {
    const target = (await page.evaluate(() => Date.now())) + leadMs;
    try {
      await page.clock.pauseAt(target);
      return target;
    } catch (error) {
      if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
      leadMs *= 2;
    }
  }
}

async function advanceClockForApiResponse(page, url, pathname, advanceMs, maxBudgetMs, trigger) {
  assert.ok(advanceMs <= maxBudgetMs, `Clock advance ${advanceMs}ms exceeds budget ${maxBudgetMs}ms for ${pathname}`);
  const origin = new URL(url).origin;
  const matches = (targetUrl) => {
    const parsed = new URL(targetUrl);
    return parsed.origin === origin && parsed.pathname === pathname;
  };
  let startedRequest;
  const requestWaiter = page.waitForRequest((request) => matches(request.url()));
  requestWaiter.catch(() => {});
  const pausedAt = await pauseClockNow(page);
  const deadline = pausedAt + maxBudgetMs;
  try {
    if (trigger) await trigger();
    await page.clock.fastForward(advanceMs);
    startedRequest = await requestWaiter;
    const virtualNow = await page.evaluate(() => Date.now());
    assert.ok(
      virtualNow <= deadline,
      `Expected ${pathname} request to start by virtual time ${deadline}ms, got ${virtualNow}ms`
    );
  } finally {
    await page.clock.resume();
  }
  const response = await startedRequest.response();
  assert.ok(response, `Expected response for ${pathname}`);
  assert.equal(new URL(response.url()).origin, origin);
  assert.equal(new URL(response.url()).pathname, pathname);
  return response;
}

async function setupBrowser(t, network, options = {}) {
  const url = sharedUrl;
  const page = await openPage(
    t,
    { viewport: { width: 900, height: 800 }, ...options },
    { acknowledgeHealthTasks: false }
  );
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(
    (address) => address.origin !== new URL(url).origin,
    (route) => route.abort()
  );
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "1.0.0",
        setupRevision: 4,
        workspace: "/fixture",
        bundleWorkspace: "/fixture/app",
        path: "/fixture/config.toml",
        target: "/fixture/config.toml",
        network,
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      },
    })
  );
  return { page, url };
}

describe("settings", { concurrency: SUITE_CONCURRENCY }, () => {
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
      const browserPromise = launchBrowser(browserScope, { acknowledgeHealthTasks: false });
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new AggregateError(errors, "Settings suite setup failed");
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
    if (errors.length > 1) throw new AggregateError(errors, "Settings suite teardown failed");
  });

  for (const saveFails of [false, true]) {
    test(`#2009: Next switches to Classic ${saveFails ? "for this session after a failed save" : "after saving"}`, async (t) => {
      const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
      await page.route("**/api/ui-preference", (route) =>
        route.fulfill(
          saveFails ? { status: 500, json: { error: "Could not write settings" } } : { json: { ui: "classic" } }
        )
      );
      await page.route("**/classic/", (route) =>
        route.fulfill({ body: "<h1>Classic fixture</h1>", contentType: "text/html" })
      );
      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const save = page.waitForResponse((response) => response.url() === `${url}/api/ui-preference`);
      save.catch(() => {});
      await page.getByRole("button", { name: "Switch to classic", exact: true }).click();
      const request = (await save).request();
      assert.equal(request.method(), "POST");
      assert.deepEqual(request.postDataJSON(), { ui: "classic" });
      assert.equal((await request.allHeaders())["x-gfc-token"], "test-shell");
      if (saveFails) {
        await page.getByText("The interface preference wasn’t saved.").waitFor();
        assert.equal(page.url(), `${url}/next/settings`);
        await page.getByRole("link", { name: "Switch once" }).click();
      }
      await page.waitForURL(`${url}/classic/`);
      await page.getByRole("heading", { name: "Classic fixture" }).waitFor(); // locator-guard: dynamic — fixture page or action label
    });
  }

  test("#2009: a blocked download opens Network and privacy without changing consent", async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
    await page.route("**/api/next/jobs?detail=1", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "offline",
              op: "health/pgs",
              kind: "job",
              created: "2026-01-01",
              status: "failed",
              output_count: 0,
              error: { code: "network_off", message: "Network access is off." },
            },
          ],
        },
      })
    );
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    await page.getByRole("link", { name: "Network settings" }).click();
    const heading = page.getByRole("heading", { name: "Network and privacy" });
    await heading.and(page.locator(":focus")).waitFor();
    assert.equal(await page.locator("#network-mode").inputValue(), "off");
  });

  test("the German interface language applies live at 1024px and shares Classic's saved preference", async (t) => {
    const { page, url } = await setupBrowser(
      t,
      { mode: "off", consent: "deferred", allowUpdateChecks: false },
      { locale: "fr-FR", viewport: { width: 1024, height: 800 } }
    );
    let saved = "en";
    await page.route("**/api/manifest", (route) =>
      route.fulfill({ json: { localizationCode: saved ?? "fr", bundleState: { localizationCode: saved } } })
    );
    await page.route("**/api/state/save", (route) => {
      saved = route.request().postDataJSON().state.localizationCode;
      return route.fulfill({ json: {} });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    await page.getByRole("combobox", { name: "Language" }).selectOption("de");
    await page.getByRole("heading", { name: "Einstellungen", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    await page.getByRole("heading", { name: "Anzeige", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    await page.getByRole("link", { name: "Bibliothek", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    await page.getByRole("link", { name: "Aufträge", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(await page.locator("html").getAttribute("lang"), "de");
    assert.equal(await page.getByRole("heading", { name: "Settings", exact: true }).count(), 0);
    await assertMainFits(page);

    await page.getByRole("link", { name: "Bibliothek", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.getByRole("heading", { name: "Bibliothek", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(await page.getByRole("heading", { name: "Library", exact: true }).count(), 0);
    await assertMainFits(page);
    await page.getByRole("link", { name: "Aufträge", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.getByRole("heading", { name: "Aufträge", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    await page.getByText("Das Schließen eines Protokolls stoppt den Auftrag nicht.").waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(await page.getByText("Closing a log doesn’t stop its job.").count(), 0);
    await assertMainFits(page);
    await page.getByRole("link", { name: "Aufgaben", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.getByRole("heading", { name: "Aufgaben", exact: true, level: 1 }).waitFor(); // locator-guard: dynamic — translation under test
    await page.getByRole("link", { name: "Referenzdaten", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.getByRole("heading", { name: "Referenzdaten", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(await page.getByRole("heading", { name: "Reference data", exact: true }).count(), 0);
    await assertMainFits(page);
    await page.getByRole("link", { name: "Einstellungen", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.reload({ waitUntil: "domcontentloaded" });
    const germanPicker = page.getByRole("combobox", { name: "Sprache" }); // locator-guard: dynamic — translation under test
    assert.equal(await germanPicker.inputValue(), "de");
    const clearedLanguage = await waitForApiResponse(page, url, "/api/state/save", () => germanPicker.selectOption(""));
    await page.getByRole("heading", { name: "Paramètres", exact: true }).waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(clearedLanguage.ok(), true);
    assert.equal(await page.locator("html").getAttribute("lang"), "fr");
    assert.equal(saved, null);
  });

  test("Setup uses one Check again button for a failed plan and the installed-program inventory", async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
    let planRequests = 0;
    let inventoryRequests = 0;
    await page.route("**/api/next/setup", (route) => {
      planRequests++;
      return route.fulfill(planRequests === 1 ? { status: 503 } : { json: { revision: 4, steps: [] } });
    });
    await page.route("**/api/next/tools", (route) => {
      inventoryRequests++;
      return route.fulfill({ json: { status: "ok", tools: [] } });
    });

    await page.goto(`${url}/next/setup`, { waitUntil: "domcontentloaded" });
    const planError = page.getByRole("alert").filter({ hasText: "Couldn’t read the setup steps." });
    await planError.waitFor();
    const recheck = page.getByRole("button", { name: "Check again", exact: true });
    await recheck.waitFor();
    assert.equal(await recheck.count(), 1);
    const inventory = page.waitForResponse(`${url}/api/next/tools`);
    inventory.catch(() => {});
    await recheck.click();
    assert.equal((await inventory).ok(), true);
    await planError.waitFor({ state: "detached" });
    assert.equal(planRequests, 2);
    assert.equal(inventoryRequests, 2);
  });

  const setupStream = (route, ...events) =>
    route.fulfill({
      contentType: "application/x-ndjson",
      body: `${events.map((event) => JSON.stringify(event)).join("\n")}\n`,
    });

  test("#2009: core setup is explicit, cancellable and repairs a failed startup", { timeout: 45_000 }, async (t) => {
    const network = { mode: "low", consent: "accepted", allowUpdateChecks: false };
    const { page, url } = await setupBrowser(t, network, { viewport: { width: 1400, height: 900 } });
    let healthy = false;
    await page.route(/\/v1\/library(\?|$)/, (route) =>
      healthy
        ? route.fulfill({ json: { people: [], unassigned: [], version: "ready" } })
        : route.fulfill({ status: 503 })
    );
    await page.route("**/api/next/setup/job-server", (route) =>
      route.fulfill({ json: { log: ["starting", "exited"] } })
    );
    await page.route("**/api/next/setup", (route) =>
      route.fulfill({
        json: {
          revision: 4,
          steps: [
            { id: "pixi", label: "Check Pixi" },
            { id: "install", label: "Install the locked CLI" },
          ],
        },
      })
    );
    await page.route("**/api/next/tools", (route) =>
      route.fulfill({
        json: { status: "ok", tools: [{ name: "samtools", group: "mandatory", status: "installed" }] },
      })
    );
    const first = Promise.withResolvers();
    const finishCancelled = Promise.withResolvers();
    const setupRequests = [];
    await page.route("**/api/setup/stream", async (route) => {
      setupRequests.push(route.request().postDataJSON());
      if (setupRequests.length === 1) {
        first.resolve();
        await finishCancelled.promise;
        return route.abort().catch(() => {});
      }
      healthy = true;
      return setupStream(
        route,
        { type: "step-start", step: { id: "install", label: "Install the locked CLI" } },
        { type: "output", text: "Verified runtime release\n" },
        { type: "step-complete", result: { id: "install", status: "ok" } },
        { type: "complete", result: { status: "ok" } }
      );
    });
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page.getByText("WGS Extract isn’t ready").waitFor();
    await page.getByText("View startup log").click();
    await page
      .getByRole("region", { name: "View startup log" })
      .getByText("WGS Extract stopped unexpectedly.", { exact: false })
      .waitFor();
    await page.getByRole("link", { name: "Open setup" }).click();
    await page.getByText("Setup may download Pixi", { exact: false }).waitFor();
    const run = page.getByRole("button", { name: "Run Setup", exact: true });
    await run.waitFor();
    assert.deepEqual(setupRequests, []);
    await run.click();
    await first.promise;
    await page.getByRole("button", { name: "Cancel Setup" }).click();
    await page.getByText("Setup cancelled.", { exact: false }).waitFor();
    finishCancelled.resolve();
    await run.click();
    await page.getByText("Setup complete.", { exact: true }).waitFor();
    assert.equal(setupRequests[1].allowLargeDownload, true);
    assert.equal(setupRequests[1].setupRevision, 4);
    const continueLink = page.getByRole("link", { name: "Continue to Library" });
    const addLink = page.getByRole("link", { name: "Add your first genome" });
    for (const action of [continueLink, addLink]) {
      await action.waitFor();
      const bounds = await action.boundingBox();
      assert.ok(bounds.y >= 0 && bounds.y + bounds.height <= 900, "Setup exit is visible without scrolling");
    }
    assert.equal(await page.getByRole("table", { name: "Required and optional programs" }).isVisible(), false);
    await page.getByText("Bundled programs", { exact: true }).click();
    await page.getByText("Installation log", { exact: true }).click();
    await page.getByRole("region", { name: "Installation log" }).getByText("Verified runtime release").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    await page.getByRole("button", { name: "Rerun Setup" }).waitFor();
    await mkdir(parityOutput, { recursive: true });
    await page.screenshot({ path: `${parityOutput}/setup-complete.png`, fullPage: true });
    await continueLink.click();
    await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
    await page.getByText("WGS Extract isn’t ready").waitFor({ state: "hidden" });
  });

  for (const width of [1440, 390]) {
    for (const colorScheme of ["light", "dark"]) {
      test(`#2907: program licence review spans its row at ${width}px in ${colorScheme}`, async (t) => {
        const { page, url } = await setupBrowser(
          t,
          { mode: "full", consent: "accepted", allowUpdateChecks: false },
          { viewport: { width, height: 1000 }, colorScheme }
        );
        const requests = [];
        let installed = false;
        await page.route("**/api/next/tools", (route) =>
          route.fulfill({
            json: {
              status: "ok",
              tools: [
                {
                  name: "dorado",
                  group: "optional",
                  status: installed ? "installed" : "missing",
                  environment: "jartools",
                  canInstall: !installed,
                  canUninstall: installed,
                  downloadSize: "1.2 GB",
                  licenseAcceptanceRequired: true,
                  license: {
                    name: "Fixture Public License",
                    terms: "Research use only",
                    url: "https://example.org/license",
                  },
                },
                { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
                { name: "plink2", group: "optional", status: "missing", environment: "jartools", canInstall: true },
              ],
            },
          })
        );
        await page.route("**/api/next/setup/tool/stream", (route) => {
          const request = route.request().postDataJSON();
          requests.push(request);
          installed = request.action === "install";
          return setupStream(route, { type: "complete", result: { exitCode: 0 } });
        });
        await page.goto(`${url}/next/programs`, { waitUntil: "domcontentloaded" });
        const table = page.getByRole("table", { name: "Required and optional programs" });
        const toolRow = table.getByRole("row", { name: /^dorado/ });
        const trigger = toolRow.getByRole("button", { name: "Review license for dorado" });
        const panel = table.locator("#tool-dorado-install-disclosure");
        await trigger.waitFor();
        assert.equal(await trigger.getAttribute("aria-expanded"), "false");
        assert.equal(await panel.isVisible(), false);
        assert.equal(await table.getByRole("button", { name: "Accept license and install" }).count(), 0);
        await trigger.focus();
        await page.keyboard.press("Enter");
        await panel.waitFor();
        assert.equal(await trigger.getAttribute("aria-expanded"), "true");
        assert.equal(await trigger.getAttribute("aria-controls"), await panel.getAttribute("id"));
        assert.equal(await panel.getAttribute("aria-labelledby"), await trigger.getAttribute("id"));
        assert.equal(await panel.getAttribute("colspan"), "4");
        const paragraphs = await panel.locator(".tool-disclosure > p").allTextContents();
        assert.match(paragraphs[0], /Oxford Nanopore Technologies.*No genome files are sent/);
        assert.equal(paragraphs[1], "1.2 GB");
        assert.equal(paragraphs[2], "Fixture Public License: Research use only");
        assert.match(paragraphs[3], /Read the full license.*https:\/\/example.org\/license/);
        const accept = panel.getByRole("button", { name: "Accept license and install" });
        await accept.waitFor();
        const [panelBox, rowBox, tableBox] = await Promise.all([
          panel.boundingBox(),
          toolRow.boundingBox(),
          table.boundingBox(),
        ]);
        assert.ok(panelBox && rowBox && tableBox);
        const expectedWidth = width > 720 ? tableBox.width : rowBox.width;
        assert.ok(
          Math.abs(panelBox.width - expectedWidth) <= 4,
          `Panel width ${panelBox.width}, row width ${expectedWidth}`
        );
        assert.ok(panelBox.y >= rowBox.y + rowBox.height - 2, "Disclosure is below the program row");
        assert.equal(await panel.evaluate((cell) => cell.scrollWidth <= cell.clientWidth), true);
        assert.equal(
          await panel.locator(".tool-disclosure").evaluate((element) => element.scrollHeight <= element.clientHeight),
          true
        );
        assert.deepEqual(requests, []);
        await panel.getByRole("button", { name: "Cancel", exact: true }).focus();
        await page.keyboard.press("Enter");
        assert.equal(await panel.isVisible(), false);
        assert.equal(await trigger.getAttribute("aria-expanded"), "false");
        assert.equal(await trigger.evaluate((button) => button === document.activeElement), true);
        await page.keyboard.press("Space");
        await panel.waitFor();
        assert.deepEqual(requests, []);
        assert.equal(
          await panel
            .locator(".tool-disclosure")
            .evaluate((element) => globalThis.getComputedStyle(element).backgroundColor),
          colorScheme === "dark" ? "rgb(25, 35, 63)" : "rgb(239, 237, 231)"
        );
        const names = () => table.locator('tbody th[scope="row"]').allTextContents();
        const assertAdjacent = async () => {
          assert.equal(
            await panel.evaluate((cell) =>
              cell.parentElement.previousElementSibling.querySelector('th[scope="row"]').getAttribute("aria-label")
            ),
            "dorado"
          );
          assert.equal(await panel.isVisible(), true);
        };
        const sortProgram = table
          .getByRole("columnheader", { name: "Program" })
          .getByRole("button", { name: "Program", exact: true });
        if (width <= 720) await page.getByRole("combobox", { name: "Sort", exact: true }).selectOption("name");
        else await sortProgram.click();
        assert.deepEqual(
          (await names()).map((name) => name.trim()),
          ["dorado", "plink2", "samtools"]
        );
        await assertAdjacent();
        if (width <= 720) await page.getByRole("button", { name: "Sort direction: Ascending", exact: true }).click();
        else await sortProgram.click();
        assert.deepEqual(
          (await names()).map((name) => name.trim()),
          ["samtools", "plink2", "dorado"]
        );
        await assertAdjacent();
        const search = page.getByRole("searchbox", { name: "Filter programs", exact: true });
        await search.fill("dorado");
        assert.deepEqual(
          (await names()).map((name) => name.trim()),
          ["dorado"]
        );
        await assertAdjacent();
        await search.fill("plink2");
        assert.equal(await panel.count(), 0);
        assert.deepEqual(
          (await names()).map((name) => name.trim()),
          ["plink2"]
        );
        await search.fill("");
        await assertAdjacent();
        await assertMainFits(page);
        // Both action kinds must be recreated closed after successful runs.
        await accept.click();
        await toolRow.getByText("Installed", { exact: true }).waitFor();
        const removeTrigger = toolRow.getByRole("button", { name: "Remove dorado", exact: true });
        const removePanel = table.locator("#tool-dorado-remove-disclosure");
        assert.equal(await removeTrigger.getAttribute("aria-expanded"), "false");
        await removeTrigger.click();
        await removePanel.getByRole("button", { name: "Remove dorado", exact: true }).click();
        await trigger.waitFor();
        assert.equal(await trigger.getAttribute("aria-expanded"), "false");
        assert.equal(await panel.isVisible(), false);
        assert.equal(await table.getByRole("button", { name: "Accept license and install" }).count(), 0);
        await trigger.click();
        await accept.click();
        await removeTrigger.waitFor();
        assert.equal(await removeTrigger.getAttribute("aria-expanded"), "false");
        assert.equal(await removePanel.isVisible(), false);
        assert.deepEqual(
          requests.map(({ action }) => action),
          ["install", "remove", "install"]
        );
      });
    }
  }

  test("#2907: narrow cards join a remove expansion after a hidden install expansion", async (t) => {
    const { page, url } = await setupBrowser(
      t,
      { mode: "full", consent: "accepted", allowUpdateChecks: false },
      { viewport: { width: 390, height: 1000 } }
    );
    await page.route("**/api/next/tools", (route) =>
      route.fulfill({
        json: {
          status: "ok",
          tools: [
            { name: "pbsv", group: "optional", status: "missing", environment: "pacbio", canInstall: true },
            { name: "sniffles", group: "optional", status: "installed", environment: "pacbio", canUninstall: true },
          ],
        },
      })
    );
    await page.goto(`${url}/next/programs`, { waitUntil: "domcontentloaded" });
    const table = page.getByRole("table", { name: "Required and optional programs" });
    await page.getByRole("combobox", { name: "Sort", exact: true }).selectOption("name");
    const row = table.getByRole("row", { name: /^pbsv/ });
    await row.getByRole("button", { name: "Remove environment", exact: true }).click();
    const panel = table.locator("#tool-pbsv-remove-disclosure");
    await panel.waitFor();
    assert.equal(await table.locator("#tool-pbsv-install-disclosure").isVisible(), false);
    assert.equal(
      await panel.evaluate((cell) =>
        cell.parentElement.previousElementSibling.previousElementSibling
          .querySelector('th[scope="row"]')
          .getAttribute("aria-label")
      ),
      "pbsv"
    );
    assert.deepEqual(
      await row.evaluate((element) => {
        const style = globalThis.getComputedStyle(element);
        return [style.borderBottomLeftRadius, style.borderBottomRightRadius];
      }),
      ["0px", "0px"]
    );
    assert.deepEqual(
      await panel.evaluate((cell) => {
        const style = globalThis.getComputedStyle(cell.parentElement);
        return [style.borderTopLeftRadius, style.borderTopRightRadius];
      }),
      ["0px", "0px"]
    );
    await assertMainFits(page);
  });

  test(
    "#2009: a blocked tool links to its licensed install and returns to the same inputs",
    { timeout: 45_000 },
    async (t) => {
      const { page, url } = await setupBrowser(t, { mode: "full", consent: "accepted", allowUpdateChecks: false });
      const license = {
        name: "Fixture Public License",
        terms: "Research use only",
        url: "https://example.org/license",
      };
      let installed = false;
      const actions = [];
      await page.route("**/v1/ops", (route) =>
        route.fulfill({ json: { ops: [{ op: "reads/basecall", kind: "job" }] } })
      );
      await page.route("**/v1/ops/reads/basecall", (route) =>
        route.fulfill({
          json: {
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            op: "reads/basecall",
            kind: "job",
            params: { required: ["input"], properties: { input: { type: "string", format: "path" } } },
          },
        })
      );
      await page.route("**/v1/estimate", (route) =>
        route.fulfill({
          json: {
            ready: installed,
            steps: [],
            uncertainty: [],
            diagnostics: installed
              ? []
              : [
                  {
                    code: "tool_missing",
                    environment: "jartools",
                    severity: "error",
                    tool: "dorado",
                    message: "dorado is not installed.",
                  },
                ],
          },
        })
      );
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({
          json: {
            status: "ok",
            tools: [
              {
                name: "dorado",
                group: "optional",
                status: installed ? "installed" : "missing",
                environment: "jartools",
                canInstall: !installed,
                canUninstall: installed,
                licenseAcceptanceRequired: true,
                license,
              },
            ],
          },
        })
      );
      await page.route("**/api/next/setup/tool/stream", (route) => {
        const body = route.request().postDataJSON();
        actions.push(body);
        installed = body.action === "install";
        return setupStream(
          route,
          { type: "output", text: "Updated local tool\n" },
          { type: "complete", result: { exitCode: 0 } }
        );
      });
      await page.clock.install();
      await page.goto(`${url}/next/task/long-reads`, { waitUntil: "domcontentloaded" });
      const input = page.locator("#tool-field-input");
      const initialEstimate = await advanceClockForApiResponse(page, url, "/v1/estimate", 450, 1_400, () =>
        input.fill("/fixture/sample.pod5")
      );
      assert.equal(initialEstimate.ok(), true);
      await page.getByRole("status").filter({ hasText: "Blocked" }).waitFor();
      await page.getByRole("link", { name: "Set up dorado" }).click();
      const current = new URL(page.url());
      assert.match(`${current.pathname}${current.search}`, /^\/next\/programs\?tool=dorado&from=task%2Flong-reads/);
      await page.getByRole("heading", { name: "Installed programs", exact: true }).waitFor();
      const dorado = page.getByRole("row", { name: /^dorado/ });
      assert.equal(await input.isVisible(), false);
      await page
        .locator("#tool-dorado-install-disclosure")
        .getByText("Oxford Nanopore Technologies (cdn.oxfordnanoportal.com)", { exact: false })
        .waitFor();
      await page.locator("#tool-dorado-install-disclosure").getByText("Research use only", { exact: false }).waitFor();
      assert.deepEqual(actions, []);
      await page
        .locator("#tool-dorado-install-disclosure")
        .getByRole("button", { name: "Accept license and install" })
        .click();
      await dorado.getByText("Remove dorado", { exact: true }).filter({ visible: true }).waitFor();
      assert.equal(actions[0].allowDownload, true);
      assert.equal(actions[0].licenseURL, license.url);
      const returnEstimate = await advanceClockForApiResponse(page, url, "/v1/estimate", 450, 1_400, async () => {
        await page.getByRole("link", { name: "Back to your task" }).click();
        await input.waitFor();
      });
      assert.equal(returnEstimate.ok(), true);
      // #2907 C6: readiness is announced once in the action area, not repeated in preflight.
      await page
        .getByRole("region", { name: "Tool actions" })
        .getByRole("status")
        .filter({ hasText: /^Ready$/ })
        .waitFor();
      assert.equal(await page.getByText("Input checks passed.", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 C6 regression for removed duplicate text
      assert.equal(await input.inputValue(), "/fixture/sample.pod5");
      await page.goto(`${url}/next/programs`, { waitUntil: "domcontentloaded" });
      await dorado.getByText("Remove dorado", { exact: true }).filter({ visible: true }).click();
      await page.locator("#tool-dorado-remove-disclosure").getByRole("button", { name: "Remove dorado" }).click();
      await page.getByText("Review license for dorado").waitFor();
      assert.deepEqual(
        actions.map(({ action }) => action),
        ["install", "remove"]
      );
    }
  );

  test("#2009: Next shows native update results only while opted in", { timeout: 45_000 }, async (t) => {
    const network = { mode: "low", consent: "accepted", allowUpdateChecks: false };
    const { page, url } = await setupBrowser(t, network);
    await page.addInitScript(() => {
      globalThis.updateChecks = [];
      globalThis.__TAURI__ = {
        core: {
          invoke: async (name) => {
            globalThis.updateChecks.push(name);
            return { currentVersion: "1.0.0", availableVersion: "1.1.0", body: "Fixture release notes." };
          },
        },
      };
    });

    await page.route("**/api/network-settings", (route) => {
      if (route.request().method() === "POST") Object.assign(network, route.request().postDataJSON());
      return route.fulfill({ json: network });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const allow = page.getByRole("checkbox", { name: "Allow update checks" });
    await allow.waitFor();
    const rail = page.getByRole("navigation", { name: "WGS Extract" });
    const update = rail.getByRole("button", { name: "Update available: 1.1.0" });
    assert.equal(await rail.getByRole("button", { name: /Open About|Update available/ }).count(), 0);
    assert.deepEqual(await page.evaluate(() => globalThis.updateChecks), []);
    await allow.click();
    await update.click();
    const about = page.getByRole("dialog");
    await about.getByText("Update available: 1.1.0").waitFor();
    await about.getByText("Release notes", { exact: true }).click();
    await about.getByText("Fixture release notes.").waitFor(); // locator-guard: dynamic — fixture metadata
    await about.getByRole("button", { name: "Done" }).click();
    await allow.click();
    await update.waitFor({ state: "detached" });
    assert.equal(await page.getByRole("region", { name: "About" }).getByText("Update available: 1.1.0").count(), 0);
    assert.deepEqual(await page.evaluate(() => globalThis.updateChecks), ["gfc_update_check"]);
  });

  test("#2009: an up-to-date version is shown inline in Settings About, not the rail", async (t) => {
    const network = { mode: "low", consent: "accepted", allowUpdateChecks: true };
    const { page, url } = await setupBrowser(t, network);
    await page.addInitScript(() => {
      globalThis.__TAURI__ = {
        core: { invoke: async () => ({ currentVersion: "1.0.0", availableVersion: null }) },
      };
    });
    await page.route("**/api/network-settings", (route) => route.fulfill({ json: network }));
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const aboutSection = page.getByRole("region", { name: "About" });
    await aboutSection.getByText("You’re up to date.").waitFor();
    await aboutSection.getByText("WGS Extract 1.0.0", { exact: true }).waitFor();
    await aboutSection.locator("details.version-details > summary").click();
    await aboutSection
      .locator("dd")
      .first()
      .filter({ hasText: /^1\.0\.0$/ })
      .waitFor();
    assert.equal(await aboutSection.getByRole("button", { name: "Open About" }).count(), 0);
    const rail = page.getByRole("navigation", { name: "WGS Extract" });
    assert.equal(await rail.getByRole("button", { name: /Open About|Update available/ }).count(), 0);
    assert.equal(await rail.getByText("1.0.0", { exact: true }).count(), 0); // locator-guard: dynamic — fixture metadata
  });

  test("#2912: Settings loads the last programs check without probing and retains it after navigation and reload", async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
    let checks = 0;
    let saved = {
      status: "ok",
      checkedAt: "2026-06-01T12:30:00Z",
      tools: [{ name: "samtools", group: "mandatory", status: "installed" }],
    };
    await page.route("**/api/next/tools", (route) => {
      if (!route.request().postDataJSON().cachedOnly) checks++;
      return route.fulfill({ json: saved });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const tools = page.getByRole("region", { name: "Installed programs" });
    await tools.getByText("1 of 1 required programs found.").waitFor();
    await tools.getByText(/^Last checked:/).waitFor();
    assert.equal(checks, 0);
    await tools.getByRole("link", { name: "Manage installed programs" }).click();
    await page.getByRole("table", { name: "Required and optional programs" }).waitFor();
    assert.equal(checks, 1);
    await page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: "Settings", exact: true })
      .click();
    await tools.getByText("1 of 1 required programs found.").waitFor();
    await page.reload({ waitUntil: "domcontentloaded" });
    await tools.getByText("1 of 1 required programs found.").waitFor();
    await tools.getByText(/^Last checked:/).waitFor();
    assert.equal(await tools.getByText("Programs haven’t been checked yet.").count(), 0);
    assert.equal(checks, 1);
    saved = { status: "check_failed", checkedAt: "2026-06-02T12:30:00Z" };
    await page.reload({ waitUntil: "domcontentloaded" });
    await tools.getByRole("alert").waitFor();
    await tools.getByText(/^Last checked:/).waitFor();
    assert.equal(checks, 1);
  });

  test("#2912: Settings ignores malformed saved programs checks without throwing", async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    let saved;
    let checks = 0;
    await page.route("**/api/next/tools", (route) => {
      if (!route.request().postDataJSON().cachedOnly) checks++;
      return route.fulfill({ json: saved });
    });
    for (const record of [
      { status: "check_failed", checkedAt: "not-a-date" },
      { status: "ok", checkedAt: "2026-06-01T12:30:00Z" },
      { status: "ok", checkedAt: "2026-06-01T12:30:00Z", tools: null },
      { status: "unknown", checkedAt: "2026-06-01T12:30:00Z" },
    ]) {
      saved = record;
      await waitForApiResponse(page, url, "/api/next/tools", () =>
        page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" })
      );
      const tools = page.getByRole("region", { name: "Installed programs" });
      await tools.getByText("Programs haven’t been checked yet.").waitFor();
      assert.equal(await tools.getByText(/^Last checked:/).count(), 0);
      assert.equal(await tools.getByRole("alert").count(), 0);
    }
    assert.equal(checks, 0);
    assert.deepEqual(errors, []);
  });

  test("#2009: Settings shows tool health without waiting for the offline check", { timeout: 45_000 }, async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
    const release = Promise.withResolvers();
    t.after(() => release.resolve());
    await page.route("**/api/next/tools", async (route) => {
      await release.promise;
      return route.fulfill({
        json: {
          status: "ok",
          tools: [
            { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
            { name: "sniffles", group: "optional", status: "missing" },
          ],
        },
      });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const tools = page.getByRole("region", { name: "Installed programs" });
    await tools.getByText("Programs haven’t been checked yet.").waitFor();
    await tools.getByRole("button", { name: "Check installed programs" }).click();
    await tools.getByRole("status").getByText("Checking installed programs…").waitFor();
    await page.getByRole("heading", { name: "Display" }).waitFor();
    release.resolve();
    await tools.getByRole("status").getByText("1 of 1 required programs found.").waitFor();
    await tools.getByText("0 of 1 optional programs found.").waitFor();
    await tools.getByRole("button", { name: "Check again" }).waitFor();
    await tools.getByRole("link", { name: "Manage installed programs" }).click();
    assert.equal(new URL(page.url()).pathname, "/next/programs");
    await page.getByRole("table", { name: "Required and optional programs" }).waitFor();
    const sidebar = page.getByRole("navigation", { name: "WGS Extract" });
    assert.equal(
      await sidebar.getByRole("link", { name: "Installed programs", exact: true }).getAttribute("aria-current"),
      "page"
    );
    assert.equal(await sidebar.getByRole("link", { name: "Settings", exact: true }).getAttribute("aria-current"), null);
    await sidebar.getByRole("link", { name: "Settings", exact: true }).click();
    await page.getByRole("heading", { name: "Settings", exact: true }).waitFor();
  });

  test("#2009 review: Switch to classic waits while a tool install streams", { timeout: 45_000 }, async (t) => {
    const { page, url } = await setupBrowser(t, { mode: "full", consent: "accepted", allowUpdateChecks: false });
    await page.route("**/api/next/tools", (route) =>
      route.fulfill({
        json: {
          status: "ok",
          tools: [{ name: "sniffles", group: "optional", status: "missing", environment: "pacbio", canInstall: true }],
        },
      })
    );
    let release = () => {};
    const held = new Promise((resolve) => (release = resolve));
    await page.route("**/api/next/setup/tool/stream", async (route) => {
      await held;
      return setupStream(route, { type: "complete", result: { exitCode: 0 } });
    });
    await page.goto(`${url}/next/programs?tool=sniffles`, { waitUntil: "domcontentloaded" });
    const switchButton = page.getByRole("button", { name: "Switch to classic", exact: true });
    assert.equal(await switchButton.isEnabled(), true);
    await page
      .locator("#tool-sniffles-install-disclosure")
      .getByRole("button", { name: "Download and install" })
      .click();
    // Leaving the page would cancel the install mid-way.
    await page.getByText("Finish the current setup or wait for jobs to start before switching.").waitFor();
    assert.equal(await switchButton.isDisabled(), true);
    release();
    await page.getByText("Program changes complete.", { exact: false }).waitFor();
    assert.equal(await switchButton.isEnabled(), true);
  });

  test(
    "#2009: Installed programs focuses the requested row in a shared Pixi environment",
    { timeout: 45_000 },
    async (t) => {
      const { page, url } = await setupBrowser(t, { mode: "full", consent: "accepted", allowUpdateChecks: false });
      let installed = false;
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({
          json: {
            status: "ok",
            tools: ["pbsv", "sniffles"].map((name) => ({
              name,
              group: "optional",
              status: installed ? "installed" : "missing",
              environment: "pacbio",
              canInstall: !installed,
              canUninstall: installed,
            })),
          },
        })
      );
      const received = [];
      await page.route("**/api/next/setup/tool/stream", (route) => {
        const { tool, action } = route.request().postDataJSON();
        received.push({ tool, action });
        installed = action === "install";
        return setupStream(route, { type: "complete", result: { exitCode: 0 } });
      });
      await page.goto(`${url}/next/programs?tool=sniffles`, { waitUntil: "domcontentloaded" });
      const inventory = page.getByRole("table", { name: "Required and optional programs" });
      const target = inventory.getByRole("row", { name: /^sniffles/ });
      await target.getByText("Set up sniffles", { exact: true }).waitFor();
      await page
        .locator("#tool-sniffles-install-disclosure")
        .getByText("locked pacbio Pixi environment", { exact: false })
        .waitFor();
      assert.equal(await target.evaluate((row) => row === document.activeElement), true);
      assert.deepEqual(received, []);
      await page
        .locator("#tool-sniffles-install-disclosure")
        .getByRole("button", { name: "Download and install" })
        .click();
      await target.getByRole("cell", { name: "Installed", exact: true }).waitFor();
      assert.deepEqual(received, [{ tool: "sniffles", action: "install" }]);
      const environment = inventory.getByRole("row", { name: /pacbio environment/ });
      await environment.getByText("Remove environment", { exact: true }).filter({ visible: true }).click();
      await page
        .locator("#tool-pbsv-remove-disclosure")
        .getByText(/removes every program it provides: pbsv, sniffles/)
        .waitFor();
      await page.locator("#tool-pbsv-remove-disclosure").getByRole("button", { name: "Remove environment" }).click();
      await target.getByRole("cell", { name: "Missing", exact: true }).waitFor();
      await page.getByRole("combobox", { name: "Show programs" }).selectOption({ label: "Installed" });
      await page.getByText("No programs match this filter.").waitFor();
      await page.getByRole("combobox", { name: "Show programs" }).selectOption({ label: "All" });
      await page.getByRole("searchbox", { name: "Filter programs" }).fill("pbsv");
      assert.equal(await inventory.getByRole("row", { name: /^sniffles/ }).count(), 0);
      await inventory.getByRole("row", { name: /^pbsv/ }).waitFor();
      assert.deepEqual(
        received.map(({ action }) => action),
        ["install", "remove"]
      );
    }
  );

  test("#2083: Storage saves the cache policy and removes only idle working copies", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 900, height: 800 }, locale: "en-US" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const config = "/fixture/config.toml";
    const values = {
      output_directory: "",
      temp_directory: "",
      keep_awake: false,
      working_copies: "auto",
      working_copy_dir: "{{bundleWorkspace}}/cache",
      working_copy_max_size: 250,
      working_copy_idle_hours: 24,
    };
    const workingCopyLabels = {
      heading: "Storage",
      policy: "SSD working copies",
      policyHelp: "Auto copies only when the whole input is read in parallel or in multiple passes.",
      auto: "Auto",
      always: "Always",
      never: "Never",
      folder: "Cache folder",
      folderDefault: "Default folder",
      folderHelp: "Changing the folder does not remove existing copies.",
      sizeCap: "Cache size cap (GiB)",
      sizeHelp: "Set to 0 to prevent new copies.",
      idleHours: "Remove after (idle hours)",
      inventory: "Current working copies",
      inventoryHelp: "Original files are not removed.",
      loading: "Checking for working copies…",
      unavailable: "Could not load working copies.",
      empty: "No working copies in this cache.",
      refresh: "Refresh copies",
      used: "Last used %{date}",
      inUse: "In use",
      idle: "Idle",
      inUseReason: "Can’t remove while a job is using it.",
      remove: "Remove now",
      removeAll: "Remove all idle",
      confirmTitle: "Remove working copies?",
      confirmHelp: "Originals are untouched. Copies will be recreated when needed if your policy allows it.",
      confirmCountOne: "%{count} working copy · %{size}",
      confirmCountMany: "%{count} working copies · %{size}",
      keep: "Keep copies",
      keptOne: "Kept %{count} copy in use.",
      keptMany: "Kept %{count} copies in use.",
      removed: "The selected idle copies are no longer listed.",
      expiry: "Unused copies expire after %{hours} h.",
    };
    const copyIDs = new Map([
      ["active.cram", "a".repeat(64)],
      ["recent.bam", "b".repeat(64)],
      ["older.bam", "c".repeat(64)],
      ["oldest.bam", "d".repeat(64)],
    ]);
    const copies = [...copyIDs].map(([name, id], i) => ({
      id,
      source: `/private/archive/${name}`,
      bytes: (4 - i) * 1e9,
      last_used: 1796400000 - i,
      in_use: i === 0,
    }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          path: config,
          target: config,
          network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
          values,
          workingCopyLabels,
        },
      })
    );
    await page.route("**/api/next/settings/save", (route) => {
      Object.assign(values, route.request().postDataJSON().values);
      return route.fulfill({ json: { values } });
    });
    const removals = [];
    let willBecomeBusy = true;
    await page.route("**/v1/working-copies**", (route) => {
      if (route.request().method() === "GET")
        return route.fulfill({
          json: {
            mode: values.working_copies,
            idle_hours: values.working_copy_idle_hours,
            max_size_gib: values.working_copy_max_size,
            copies,
          },
        });
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      removals.push(id);
      const index = copies.findIndex((copy) => copy.id === id);
      if (id === copyIDs.get("older.bam") && willBecomeBusy) {
        willBecomeBusy = false;
        copies[index].in_use = true;
        return route.fulfill({
          status: 409,
          json: { error: { code: "working_copy_busy", message: "Working copy is in use." } },
        });
      }
      copies.splice(index, 1);
      return route.fulfill({ json: { removed: true } });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const copiesControl = page.getByRole("region", { name: "Folders" }).locator("summary").filter({
      hasText: "SSD working copies",
    });
    await copiesControl.click();
    const inventory = page.getByRole("group", { name: "Current working copies" });
    // #2907 E6: one visible policy title, with the select's exact accessible label preserved.
    const policy = page.getByRole("combobox", { name: "SSD working copies", exact: true });
    assert.equal(await policy.count(), 1);
    assert.equal(await copiesControl.innerText(), "SSD working copies");
    assert.equal(await page.locator("#storage-policy-label").getAttribute("class"), "visually-hidden");
    assert.equal(await policy.getAttribute("aria-labelledby"), "storage-policy-label");
    assert.equal(await policy.getAttribute("aria-describedby"), "storage-policy-help");
    const row = (name) => inventory.getByRole("listitem").filter({ hasText: name });
    const remove = (name) => row(name).getByRole("button", { name: "Remove now" });
    await row("active.cram").getByText("Can’t remove while a job is using it.").waitFor();
    assert.equal(await remove("active.cram").isDisabled(), true);
    assert.match(await row("active.cram").innerText(), /4 GB · Last used/);
    assert.doesNotMatch(await inventory.innerText(), /\/private\//);

    const cacheFolder = page.getByLabel("Cache folder", { exact: false });
    const save = page.getByRole("button", { name: "Save settings" });
    assert.equal(await cacheFolder.inputValue(), "/fixture/app/cache");
    assert.equal(await save.isDisabled(), true);
    await policy.selectOption("always");
    await save.click();
    await page.getByText("Settings saved.", { exact: true }).waitFor();
    assert.equal(values.working_copy_dir, "{{bundleWorkspace}}/cache");
    await cacheFolder.fill("~/ssd");
    await page.getByLabel("Cache size cap (GiB)", { exact: false }).fill("8.5");
    await page.getByLabel("Remove after (idle hours)", { exact: true }).fill("3.5");
    assert.equal(await remove("recent.bam").isDisabled(), true);
    await save.click();
    await inventory.getByText("Unused copies expire after 3.5 h.", { exact: false }).waitFor();
    await page.getByText("Settings saved.", { exact: true }).waitFor();
    await page.reload({ waitUntil: "domcontentloaded" });
    await copiesControl.click();
    assert.equal(await page.getByLabel("Cache folder", { exact: false }).inputValue(), "~/ssd");
    assert.equal(await policy.inputValue(), "always");
    assert.equal(await page.getByLabel("Cache size cap (GiB)", { exact: false }).inputValue(), "8.5");

    const dialog = page.getByRole("dialog", { name: "Remove working copies?" });
    const confirm = dialog.getByRole("button", { name: "Remove now" });
    await remove("recent.bam").click();
    await dialog.getByText("1 working copy · 3 GB").waitFor();
    await dialog.getByText(/Originals are untouched\. Copies will be recreated when needed/).waitFor();
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(removals.length, 0);

    await inventory.getByRole("button", { name: "Remove all idle" }).click();
    await dialog.getByText("3 working copies · 6 GB").waitFor();
    assert.equal(removals.length, 0);
    await confirm.click();
    await inventory.getByRole("status").filter({ hasText: "Kept 1 copy in use." }).waitFor();
    await row("older.bam").getByText("Can’t remove while a job is using it.").waitFor();
    await row("recent.bam").waitFor({ state: "detached" });
    await row("oldest.bam").waitFor({ state: "detached" });
    assert.deepEqual(removals, [...copyIDs.values()].slice(1));
    assert.equal(await inventory.getByRole("button", { name: "Remove all idle" }).isDisabled(), true);

    copies.find(({ id }) => id === copyIDs.get("older.bam")).in_use = false;
    await inventory.getByRole("button", { name: "Refresh copies" }).click();
    await remove("older.bam").click();
    await dialog.getByText("1 working copy · 2 GB").waitFor();
    await confirm.click();
    await row("older.bam").waitFor({ state: "detached" });
    await row("active.cram").waitFor();
    await page.setViewportSize({ width: 420, height: 800 });
    await assertMainFits(page);
  });

  test("#2101: Settings shows job history usage and saves a count and byte limit", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 900, height: 800 }, locale: "en-US" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const config = "/fixtures/wgs-extract/config.toml";
    const values = {
      output_directory: "",
      temp_directory: "",
      keep_awake: false,
      server_job_history_min_jobs: 100,
      server_job_history_max_bytes: 64 * 1024 ** 2,
    };
    let usageAvailable = true;
    const saves = [];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          workspace: "/fixtures/wgs-extract",
          bundleWorkspace: "/fixtures/app",
          path: config,
          target: config,
          network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
          jobHistoryLabels: {
            title: "Job history",
            minimum: "Keep at least (jobs)",
            maximum: "Use up to (MiB)",
            usageMany: "%{count} jobs · %{size} MiB",
            loading: "Checking usage…",
            unavailable: "Job history usage is unavailable.",
            help: "Recent and protected jobs may use more space.",
          },
          values,
        },
      })
    );
    await page.route("**/v1/job-history", (route) =>
      usageAvailable
        ? route.fulfill({ json: { jobs: 212, bytes: 380_000_000, min_jobs: 100, max_bytes: 64 * 1024 ** 2 } })
        : route.fulfill({ status: 503 })
    );
    await page.route("**/api/next/settings/save", (route) => {
      const saved = route.request().postDataJSON();
      saves.push(saved);
      Object.assign(values, saved.values);
      return route.fulfill({ json: { values } });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const row = page.getByRole("group", { name: "Job history", exact: true });
    await row.getByText("212 jobs · 362.4 MiB").waitFor();
    const borders = await row.evaluate((field) => {
      const style = globalThis.globalThis.getComputedStyle(field);
      return [style.borderBlockStartWidth, style.borderBlockStartStyle, style.borderBlockEndWidth];
    });
    assert.deepEqual(borders, ["1px", "solid", "0px"], "the Job history row has only a top divider");
    const minimum = row.getByRole("spinbutton", { name: "Keep at least (jobs)" });
    const maximum = row.getByRole("spinbutton", { name: "Use up to (MiB)" });
    assert.equal(await minimum.inputValue(), "100");
    assert.equal(await maximum.inputValue(), "64");
    await minimum.fill("-1");
    await page.getByRole("button", { name: "Save settings" }).click();
    assert.equal(saves.length, 0);
    await minimum.fill("125");
    await maximum.fill("96.5");
    await page.getByRole("button", { name: "Save settings" }).click();
    await page.getByRole("status").filter({ hasText: "Settings saved" }).waitFor();
    assert.deepEqual(saves, [
      {
        path: config,
        target: config,
        values: { server_job_history_min_jobs: 125, server_job_history_max_bytes: 101187584 },
      },
    ]);

    await page.setViewportSize({ width: 420, height: 800 });
    await assertMainFits(page);
    await mkdir(output, { recursive: true });
    await row.screenshot({ path: `${output}/job-history-${sharedBrowser.browserType().name()}.png` });
    usageAvailable = false;
    await page.reload({ waitUntil: "domcontentloaded" });
    await row.getByText("Job history usage is unavailable.").waitFor();
    assert.equal(await minimum.inputValue(), "125");
    assert.equal(await maximum.inputValue(), "96.5");
  });

  test("#2052: Next preserves workspace move recovery details across reloads", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 900, height: 800 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const original = "/home/fixture/wgs-extract";
    const destination = "/fixtures/new-volume/wgs-extract";
    const recovery = "/fixtures/workspace-move-recovery-1/wgs-extract";
    const rollback = `The original folder is safe at ${recovery}, but could not be restored to ${original}.`;
    let workspace = original;
    const targets = [];
    let event = { type: "error", error: rollback };
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          workspace,
          workspaceLabel: workspace === original ? "~/wgs-extract" : workspace,
          workspaceDefault: workspace === original ? undefined : "~/wgs-extract",
          bundleWorkspace: "/fixtures/app",
          path: `${workspace}/config.toml`,
          target: `${workspace}/config.toml`,
          values: { output_directory: "", temp_directory: "", keep_awake: false },
          network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
        },
      })
    );
    await page.route("**/api/path/pick", (route) => {
      assert.equal(route.request().postDataJSON().defaultPath, original);
      return route.fulfill({ json: { path: destination, cancelled: false } });
    });
    await page.route("**/api/workspace-location/move", (route) => {
      const { folder } = route.request().postDataJSON();
      targets.push(folder);
      if (folder === null) workspace = original;
      return route.fulfill({
        contentType: "application/x-ndjson",
        body: `${JSON.stringify(event)}\n`,
      });
    });
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    const chooseMove = page.getByRole("button", { name: "Move…", exact: true });
    const confirm = page.getByRole("button", { name: "Move folder", exact: true });
    await chooseMove.click();
    await page.getByRole("group", { name: "Move your files folder here?" }).getByText(destination).waitFor();
    await confirm.click();
    await page.getByRole("alert").filter({ hasText: rollback }).waitFor();

    event = { type: "complete", remainingSource: recovery };
    workspace = destination;
    await confirm.click();
    const notice = page.getByRole("status").filter({ hasText: recovery });
    await notice.waitFor();
    await page.getByText(destination, { exact: true }).waitFor();
    await page.reload({ waitUntil: "domcontentloaded" });
    await notice.waitFor();
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/settings-workspace-recovery.png` });
    await page.getByRole("button", { name: "Dismiss recovery notice" }).click();
    await page.reload({ waitUntil: "domcontentloaded" });
    await chooseMove.waitFor();
    assert.equal(await notice.count(), 0);
    event = { type: "complete" };
    await page.getByRole("button", { name: "Use default", exact: true }).click();
    await page.getByRole("group", { name: "Move your files folder here?" }).getByText("~/wgs-extract").waitFor(); // locator-guard: dynamic — fixture path
    assert.deepEqual(targets, [destination, destination]);
    await confirm.click();
    await page.getByRole("button", { name: "Use default", exact: true }).waitFor({ state: "hidden" });
    await page.getByText("~/wgs-extract", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    assert.deepEqual(targets, [destination, destination, null]);
    assert.equal(await page.getByRole("button", { name: "Use default", exact: true }).count(), 0);
  });

  test("installation help asks the desktop again before opening a public URL", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          network: { consent: "accepted", mode: "full" },
        },
      })
    );
    await page.route("**/api/next/tools", (route) => route.fulfill({ status: 503 }));
    const opened = [];
    await page.route("**/api/docs/open", (route) => {
      const body = route.request().postDataJSON();
      opened.push(body);
      return route.fulfill({ json: { ok: true } });
    });
    await page.goto(`${url}/next/programs`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "Installed programs", exact: true }).waitFor();
    const helpButton = page.getByRole("button", { name: "Program installation instructions" });
    assert.equal(await helpButton.getAttribute("href"), null);
    await helpButton.evaluate((element) => element.click());
    assert.deepEqual(opened, []);
    const openedDoc = await waitForApiResponse(page, url, "/api/docs/open", () => helpButton.click());
    assert.equal(openedDoc.ok(), true);
    assert.deepEqual(opened, [{ url: "https://wgse.bio/wgsextract-cli/install.html" }]);
  });

  test("first-run Next setup stays offline and job settings require Save", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(
      t,
      { viewport: { width: 1440, height: 900 }, colorScheme: "light" },
      { acknowledgeHealthTasks: false }
    );
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const network = { consent: "pending", mode: "automatic", detectedCost: "unknown", allowUpdateChecks: true };
    const calls = [];
    const outbound = [];
    let ui = "classic";
    let colorTheme = "system";
    let values = {
      output_directory: "/fixtures/original ",
      temp_directory: "",
      atomic_outputs: false,
      keep_awake: false,
      server_max_jobs: 1,
    };
    await page.route(
      (target) => target.origin !== new URL(url).origin,
      (route) => {
        outbound.push(route.request().url());
        return route.abort();
      }
    );
    await page.route(/\/v1\/library(\?|$)/, (route) => route.fulfill({ status: 404 }));
    const previewOrigin = new URL(url).origin;
    const passiveJobs = page.waitForRequest((request) => {
      const parsed = new URL(request.url());
      return parsed.origin === previewOrigin && parsed.pathname === "/api/next/jobs";
    });
    passiveJobs.catch(() => {});
    // #2785: the shared jobs store also opens the same-origin job event stream.
    const passiveJobEvents = page.waitForRequest((request) => {
      const parsed = new URL(request.url());
      return parsed.origin === previewOrigin && parsed.pathname === "/api/next/jobs/events";
    });
    passiveJobEvents.catch(() => {});
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const { pathname, searchParams } = new URL(request.url());
      if (pathname === "/api/manifest" && request.method() === "GET") {
        return route.fulfill({ json: { localizationCode: "en" } });
      }
      if (pathname === "/api/next/jobs" && request.method() === "GET" && !searchParams.has("connect")) {
        return route.fulfill({ json: { jobs: [] } });
      }
      if (pathname === "/api/next/jobs/events" && request.method() === "GET" && !searchParams.has("connect")) {
        return route.fulfill({ contentType: "text/event-stream", body: "" });
      }
      // #2912: reading local history does not run a programs check.
      if (pathname === "/api/next/tools" && request.postDataJSON().cachedOnly) {
        assert.deepEqual(request.postDataJSON(), { cachedOnly: true });
        return route.fulfill({ json: null });
      }
      calls.push(pathname);
      if (pathname === "/api/next/settings") {
        return route.fulfill({
          json: {
            network,
            ui,
            colorTheme,
            appVersion: "9.8.7",
            hostName: "Example workstation",
            workspace: "/home/fixture/wgs-extract",
            workspaceLabel: "~/wgs-extract",
            workspaceFreeBytes: 120_000_000_000,
            bundleWorkspace: "/fixtures/app",
            displayPath: "{{usersWorkspace}}/config.toml",
            path: "/fixtures/wgs-extract/config.toml",
            target: "/fixtures/wgs-extract/config.toml",
            values,
          },
        });
      }
      if (pathname === "/api/network-settings") {
        Object.assign(network, request.postDataJSON());
        if (network.consent === "deferred") network.allowUpdateChecks = false;
        return route.fulfill({ json: network });
      }
      if (pathname === "/api/next/tools") {
        const { diagnostics } = request.postDataJSON();
        return route.fulfill({
          json: {
            status: "ok",
            cliVersion: "0.12.0",
            tools: [
              {
                name: "samtools",
                group: "mandatory",
                status: "installed",
                version: "1.21",
                ...(diagnostics && { location: "~/bin/samtools" }),
              },
              { name: "bcftools", group: "mandatory", status: "blocked", note: "Could not load the shared library." },
              { name: "vep", group: "optional", status: "missing", environment: "vep", canInstall: true },
              {
                name: "dorado",
                group: "optional",
                status: "missing",
                environment: "jartools",
                canInstall: true,
                licenseAcceptanceRequired: true,
                license: {
                  name: "Example Public License",
                  terms: "Research use only",
                  url: "https://example.org/license",
                },
              },
              {
                name: "other-tool",
                group: "optional",
                status: "missing",
                environment: "jartools",
                canInstall: true,
                licenseAcceptanceRequired: true,
              },
              {
                name: "optional-tool",
                group: "optional",
                status: "unavailable",
                note: "Not built for this architecture.",
              },
            ],
          },
        });
      }
      if (pathname === "/api/state/save") {
        ({ colorTheme } = request.postDataJSON().state);
        return route.fulfill({ json: {} });
      }
      if (pathname === "/api/ui-preference") {
        ({ ui } = request.postDataJSON());
        return route.fulfill({ json: { ui } });
      }
      if (pathname === "/api/next/settings/save") {
        const { path, target, values: patch } = request.postDataJSON();
        assert.equal(path, "/fixtures/wgs-extract/config.toml");
        assert.equal(target, path);
        values = { ...values, ...patch };
        return route.fulfill({ json: { values } });
      }
      return route.abort();
    });
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();
    const top = page.getByRole("banner");
    assert.equal(await top.count(), 0);
    await page.getByText("~/wgs-extract", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    await page.getByText("120 GB free on this volume").waitFor();
    assert.doesNotMatch(await page.getByRole("main").innerText(), /\/home\/fixture/);
    await assertMainFits(page);
    const snapshot = await passiveJobs;
    assert.equal(snapshot.method(), "GET");
    assert.equal(new URL(snapshot.url()).searchParams.has("connect"), false);
    const jobEvents = await passiveJobEvents;
    assert.equal(jobEvents.method(), "GET");
    assert.equal(new URL(jobEvents.url()).searchParams.has("connect"), false);
    assert.deepEqual(outbound, []);
    assert.deepEqual(calls, ["/api/next/settings"]);
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/setup-light.png` });
    await page.getByRole("button", { name: "Stay offline" }).click();
    const continueLink = page.getByRole("link", { name: "Continue to Library" });
    await continueLink.waitFor();
    await page.waitForFunction(() => document.activeElement?.textContent?.trim() === "Continue to Library");
    assert.deepEqual(calls, ["/api/next/settings", "/api/network-settings"]);
    await page.getByRole("button", { name: "Check installed programs" }).click();
    const summary = page.getByRole("status").filter({ hasText: "1 of 2 required programs found" });
    await summary.getByText("0 of 4 optional programs found.").waitFor();
    await summary.getByText(/bcftools/).waitFor();
    assert.deepEqual(calls, ["/api/next/settings", "/api/network-settings", "/api/next/tools"]);
    const toolTable = page.getByRole("table", { name: "Required and optional programs" });
    assert.equal(await toolTable.count(), 0);
    await page.emulateMedia({ colorScheme: "dark" });
    await page.screenshot({ path: `${output}/setup-dark.png` });
    await page.getByRole("link", { name: "Manage optional programs" }).click();
    const inventory = page.getByRole("table", { name: "Required and optional programs" });
    assert.equal(await inventory.getByText("Mandatory", { exact: true }).count(), 0);
    const samtools = inventory
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "samtools", exact: true }) });
    assert.match(await samtools.innerText(), /Installed.*1\.21/s);
    await samtools.getByText("Details", { exact: true }).click();
    await samtools.getByText("~/bin/samtools", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    const blocked = inventory.getByRole("row", { name: /^bcftools/ });
    await blocked.getByText("Details", { exact: true }).click();
    await blocked.getByText("Could not load the shared library.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    await inventory.getByRole("row", { name: /^vep/ }).getByText("Missing", { exact: true }).waitFor();
    await inventory.getByText("Unavailable on this platform", { exact: true }).waitFor();
    await inventory.getByRole("row", { name: /^vep/ }).getByText("Install vep", { exact: true }).waitFor();
    const licensed = page.getByRole("button", { name: "Accept license and install" });
    assert.equal(await licensed.isVisible(), false);
    await page.getByText("Review license for dorado", { exact: true }).click();
    await licensed.waitFor();
    assert.equal(await licensed.isDisabled(), true);
    await page.getByText("Example Public License", { exact: true }).waitFor(); // locator-guard: dynamic — fixture metadata
    await page.getByText("https://example.org/license", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
    await page.getByText("Review license for other-tool", { exact: true }).click();
    await page.getByText(/License details couldn’t be loaded/).waitFor();
    assert.equal(await page.getByRole("button", { name: "Accept license and install" }).last().isDisabled(), true);
    await page.getByText("Found, but failed to run", { exact: true }).waitFor();
    await page.screenshot({ path: `${output}/install-dark.png` });
    await page.emulateMedia({ colorScheme: "light" });
    await page.screenshot({ path: `${output}/install-light.png` });
    await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
    await page.getByRole("heading", { name: "Settings" }).waitFor();
    await top.getByRole("status").getByText("Disconnected", { exact: true }).waitFor();
    assert.equal(await top.getByText("This computer", { exact: true }).count(), 0);
    assert.doesNotMatch(await top.innerHTML(), /Example workstation/);
    await page.getByText("~/wgs-extract", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    assert.equal(await page.getByRole("combobox", { name: "Network mode" }).inputValue(), "off");
    assert.equal(await page.getByRole("checkbox", { name: /allow update checks/i }).isChecked(), false);
    await page.screenshot({ path: `${output}/settings-light.png` });
    const save = page.getByRole("button", { name: "Save settings" });
    assert.equal(await save.isDisabled(), true);
    const atomic = page.getByRole("checkbox", { name: /write outputs atomically/i });
    const keepAwake = page.getByRole("checkbox", { name: /keep this computer awake/i });
    const concurrency = page.getByRole("spinbutton", { name: /concurrent analysis jobs/i });
    for (const colorScheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme });
      await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, colorScheme);
      const ratio = await keepAwake.evaluate((input) => {
        function luminance(color) {
          const [r, g, b] = color.match(/\d+/g).map((component) => {
            const value = Number(component) / 255;
            return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
          });
          return r * 0.2126 + g * 0.7152 + b * 0.0722;
        }
        const track = luminance(globalThis.globalThis.getComputedStyle(input).backgroundColor);
        const knob = luminance(globalThis.globalThis.getComputedStyle(input, "::after").backgroundColor);
        return (Math.max(track, knob) + 0.05) / (Math.min(track, knob) + 0.05);
      });
      assert.ok(ratio >= 3, `The unchecked switch has ${ratio.toFixed(2)}:1 contrast in ${colorScheme}`);
    }
    await page.emulateMedia({ colorScheme: "light" });
    await atomic.check();
    await keepAwake.check();
    await concurrency.fill("2");
    const interfaceSelect = page.getByRole("combobox", { name: "Interface", exact: true });
    await interfaceSelect.selectOption({ label: "New interface" });
    await page.waitForFunction(() => document.querySelector("#startup-ui")?.value === "next");
    assert.equal(await atomic.isChecked(), true);
    assert.equal(await keepAwake.isChecked(), true);
    assert.equal(values.server_max_jobs, 1);
    assert.equal(calls.includes("/api/next/settings/save"), false);
    await save.click();
    await page.getByRole("status").filter({ hasText: "Settings saved. Restart WGS Extract" }).waitFor();
    assert.equal(values.server_max_jobs, 2);
    assert.equal(values.atomic_outputs, true);
    assert.equal(await save.isDisabled(), true);
    const theme = page.getByRole("group", { name: "Color theme" });
    const system = theme.getByRole("radio", { name: "System" });
    await system.focus();
    await system.press("ArrowRight");
    const savedTheme = page.waitForResponse((response) => {
      const parsed = new URL(response.url());
      return (
        parsed.origin === previewOrigin &&
        parsed.pathname === "/api/state/save" &&
        response.request().postDataJSON().state.colorTheme === "dark"
      );
    });
    savedTheme.catch(() => {});
    await theme.getByRole("radio", { name: "Light" }).press("ArrowRight");
    await page.screenshot({ path: `${output}/settings-dark.png` });
    // #2009 review: the desktop origin changes every launch, so the theme must come back from the host.
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    assert.ok((await savedTheme).ok());
    assert.equal(colorTheme, "dark");
    await page.evaluate(() => globalThis.localStorage.clear());
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    assert.equal(await theme.getByRole("radio", { name: "Dark" }).isChecked(), true);
    const aboutSection = page.getByRole("region", { name: "About" });
    await aboutSection.locator("details.version-details > summary").click();
    const systemName = aboutSection.getByText("Example workstation"); // locator-guard: dynamic — fixture metadata
    await systemName.waitFor();
    assert.equal(await systemName.isVisible(), true);
    await aboutSection.getByText("Computer name", { exact: true }).waitFor();
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("wgsextract-gui-show-about")));
    const about = page.getByRole("dialog", { name: "About WGS Extract" });
    await about.locator("details.version-details > summary").click();
    await about.getByText("Desktop app", { exact: true }).waitFor();
    await about
      .locator("dd")
      .first()
      .filter({ hasText: /^9\.8\.7$/ })
      .waitFor();
    await about.getByRole("button", { name: "Done" }).click();
    await about.waitFor({ state: "detached" });
    assert.deepEqual(outbound, []);
  });

  test(
    "#2684: browser-mode Settings folder inputs show placeholder text and Installed programs keeps Version not reported on one line",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1440, height: 900 }, locale: "en-US" });
      page.setDefaultTimeout(15_000);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell";
      });
      await page.route("**/v1/library?include_unlisted=1", (route) =>
        route.fulfill({ json: { people: [], unassigned: [] } })
      );
      await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            remote: true,
            bundleGeneration: 1,
            network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
            workspace: "/fixtures/wgs-extract",
            workspaceLabel: "~/wgs-extract",
            bundleWorkspace: "/fixtures/app",
            displayPath: "{{usersWorkspace}}/config.toml",
            path: "/fixtures/wgs-extract/config.toml",
            target: "/fixtures/wgs-extract/config.toml",
            values: { output_directory: "", temp_directory: "/fixtures/temp", log_dir: "", keep_awake: false },
          },
        })
      );
      await page.route("**/api/next/settings/storage", (route) => route.fulfill({ json: { placement: {} } }));
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({
          json: {
            status: "ok",
            cliVersion: "0.16.1",
            tools: [
              { name: "samtools", group: "mandatory", status: "installed", version: "1.24" },
              { name: "custom-tool", group: "optional", status: "installed" },
            ],
          },
        })
      );

      // 1. Browser/remote-mode Settings folder inputs have clear localized placeholder text.
      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const tempRow = page.getByRole("group", { name: "Temporary work" });
      const folderInput = tempRow.getByRole("textbox", { name: "Folder path on the app's computer" });
      await folderInput.waitFor();
      assert.equal(await folderInput.getAttribute("placeholder"), "Enter a folder path…");
      const chooseBtn = tempRow.getByRole("button", { name: "Choose folder…" });
      assert.equal(await chooseBtn.isDisabled(), true);
      await folderInput.fill("/fixtures/fast-ssd/temp");
      assert.equal(await chooseBtn.isDisabled(), false);

      // 2. Installed programs keeps "Version not reported" on a single line at desktop widths.
      await page.goto(`${url}/next/programs`, { waitUntil: "domcontentloaded" });
      const inventory = page.getByRole("table", { name: "Required and optional programs" });
      const versionCell = inventory.getByRole("row", { name: /^custom-tool/ }).locator("td.tool-version");
      await versionCell.getByText("Version not reported", { exact: true }).waitFor();
      const metrics = await versionCell.evaluate((cell) => {
        const style = globalThis.globalThis.getComputedStyle(cell);
        const range = document.createRange();
        range.selectNodeContents(cell);
        const rects = [...range.getClientRects()].filter((r) => r.width > 0 && r.height > 0);
        return { whiteSpace: style.whiteSpace, lineCount: rects.length };
      });
      assert.equal(metrics.whiteSpace, "nowrap", `Expected nowrap on .tool-version, got ${metrics.whiteSpace}`);
      assert.equal(metrics.lineCount, 1, `Expected "Version not reported" on 1 line, got ${metrics.lineCount} lines`);
      await assertMainFits(page);
    }
  );

  test(
    "#2739: Setup checklist gives Review reference data clean spacing, links Continue to Library even with alignments, and scrolls Network settings to #network",
    { timeout: 45_000 },
    async (t) => {
      const { page, url } = await setupBrowser(
        t,
        { mode: "off", consent: "deferred", allowUpdateChecks: false },
        { viewport: { width: 1280, height: 720 } }
      );
      await page.route("**/v1/library*", (route) =>
        route.fulfill({
          json: {
            version: "1",
            people: [
              {
                id: "p".repeat(32),
                name: "Ada Lovelace",
                files: [
                  {
                    id: "f".repeat(64),
                    name: "ada.cram",
                    kind: "CRAM",
                    build: "GRCh38",
                    size_bytes: 1_000_000,
                    status: "ready",
                  },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.goto(`${url}/next/setup`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();

      // #2907 A10: numbered Setup steps use the shared section-heading gap.
      assert.deepEqual(
        await page
          .locator(".setup-steps > li > h2")
          .evaluateAll((headings) => headings.map((heading) => globalThis.getComputedStyle(heading).marginBottom)),
        ["10px", "10px", "10px"]
      );
      // 1. Primary CTA always reads "Continue to Library" -> /next/ even when alignments exist.
      const continueLink = page.getByRole("link", { name: "Continue to Library" });
      await continueLink.waitFor();
      assert.equal(await continueLink.getAttribute("href"), "/next/");

      // 2. "Review reference data" button in checklist step 3 has clean vertical breathing room below the help text.
      const spacing = await page.evaluate(() => {
        const step = document.querySelectorAll("ol.setup-steps > li")[2];
        const paragraphs = step ? [...step.querySelectorAll("p")] : [];
        const lastP = paragraphs.at(-1);
        const button = step?.querySelector("a.ui-button");
        return {
          gap:
            lastP && button ? Math.round(button.getBoundingClientRect().top - lastP.getBoundingClientRect().bottom) : 0,
        };
      });
      assert.ok(
        spacing.gap >= 8,
        `Expected >= 8px vertical gap above Review reference data button, got ${spacing.gap}px`
      );

      // 3. "Network settings" links to /next/settings#network and scrolls the Network section into view.
      const networkLink = page.getByRole("link", { name: "Network settings" });
      assert.equal(await networkLink.getAttribute("href"), "/next/settings#network");
      await networkLink.click();
      await page.waitForURL(/\/next\/settings#network$/);
      const networkSection = page.locator("section#network");
      await networkSection.waitFor();
      await page.waitForFunction(() => document.activeElement?.id === "network-title");
      const inView = await networkSection.evaluate((el) => {
        const rect = el.getBoundingClientRect();
        return { top: Math.round(rect.top), viewportHeight: globalThis.innerHeight };
      });
      assert.ok(
        inView.top >= 0 && inView.top < inView.viewportHeight,
        `Expected #network section scrolled into viewport: ${JSON.stringify(inView)}`
      );
      await assertMainFits(page);
    }
  );

  test(
    "#3033: no stylesheet is loading when parsing ends, so WebKit leaves focus alone while the address has a #section",
    { timeout: 45_000 },
    async (t) => {
      const { page, url } = await setupBrowser(t, { mode: "off", consent: "deferred", allowUpdateChecks: false });
      await page.route("**/next/assets/*.css", async (route) => {
        await new Promise((resolve) => setTimeout(resolve, 200));
        await route.continue();
      });
      await page.addInitScript(() => {
        document.addEventListener("DOMContentLoaded", () => {
          globalThis.__stylesLoadingAfterParse = [...document.querySelectorAll('link[rel="stylesheet"]')]
            .filter((link) => !link.sheet)
            .map((link) => new URL(link.href).pathname);
        });
      });
      await page.goto(`${url}/next/settings#network`, { waitUntil: "domcontentloaded" });
      assert.deepEqual(await page.evaluate(() => globalThis.__stylesLoadingAfterParse), []);
      await page.waitForFunction(() => document.activeElement?.id === "network-title");

      const field = page.locator("section#network input").first();
      await field.focus();
      await page.evaluate(async () => {
        const style = document.createElement("style");
        style.textContent = ".issue-3033 { color: inherit; }";
        document.head.append(style);
        await new Promise((resolve) => setTimeout(resolve, 100));
      });
      assert.equal(
        await field.evaluate((element) => element === document.activeElement),
        true,
        "Adding styles must not take focus from the field in use"
      );
    }
  );

  test(
    "Direct Report issue opens /next/report-issue with local screenshots, open-failure recovery, and legacy #report-issue redirect",
    { timeout: 60_000 },
    async (t) => {
      const { page, url } = await setupBrowser(t, {
        mode: "full",
        consent: "accepted",
        detectedCost: "unconstrained",
        allowUpdateChecks: false,
      });
      await page.addInitScript(() => {
        globalThis.__copiedImages = [];
        globalThis.__createdBlobUrls = [];
        globalThis.__revokedBlobUrls = [];
        const origCreate = URL.createObjectURL.bind(URL);
        const origRevoke = URL.revokeObjectURL.bind(URL);
        URL.createObjectURL = (blob) => {
          const created = origCreate(blob);
          globalThis.__createdBlobUrls.push(created);
          return created;
        };
        URL.revokeObjectURL = (blobUrl) => {
          globalThis.__revokedBlobUrls.push(blobUrl);
          return origRevoke(blobUrl);
        };
        Object.defineProperty(globalThis.navigator, "clipboard", {
          configurable: true,
          value: {
            writeText: async (text) => {
              globalThis.__copiedText = text;
            },
            write: async (items) => {
              globalThis.__copiedImages.push(items.length);
            },
          },
        });
      });

      let openResponse = {
        status: 500,
        json: { error: "Could not open problem report in the system browser.", code: "open_failed" },
      };
      await page.route("**/api/next/problem-report/preview", (route) =>
        route.fulfill({
          json: {
            id: "draft-1",
            title: "Problem with wgsextract 0.16.1",
            description: null,
            diagnostics:
              "### Environment\n\n- wgsextract: 0.16.1 (source checkout, git 75aa5c97b)\n- Folders:\n  - Folder 1 (current folder): <path>/<name> — 120.5 GiB free",
            shortened: false,
          },
        })
      );
      await page.route("**/api/next/problem-report/open", (route) => route.fulfill(openResponse));

      // Settings page no longer buries a <details id="report-issue"> accordion.
      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Settings" }).waitFor();
      assert.equal(await page.locator("details#report-issue").count(), 0);

      // The dedicated full-page entry keeps the existing submission flow.
      await page.goto(`${url}/next/report-issue`, { waitUntil: "domcontentloaded" });
      const nav = page.getByRole("navigation", { name: "WGS Extract" });
      await page.waitForFunction(() => globalThis.location.pathname === "/next/report-issue");
      await page.getByRole("heading", { name: "Report issue", exact: true }).waitFor();
      assert.equal(
        await nav.getByRole("link", { name: "Report issue", exact: true }).getAttribute("aria-current"),
        "page"
      );
      assert.equal(await nav.getByRole("link", { name: "Settings", exact: true }).getAttribute("aria-current"), null);

      const reportSection = page.locator("#report-issue");
      await reportSection.waitFor();

      // Local Screenshots section: privacy notice, reject bad/corrupt files, file attach, paste, Copy image, Save PNG, Remove + URL revocation + focus restoration.
      const screenshotsRegion = page.getByRole("region", { name: "Screenshots (optional)" });
      await screenshotsRegion
        .getByText("Screenshots stay on this computer and are never uploaded automatically.", { exact: false })
        .waitFor();

      // Plain text renamed bad.png is rejected with localized validation error and adds no card.
      await screenshotsRegion.locator('input[type="file"]').setInputFiles({
        name: "bad.png",
        mimeType: "image/png",
        buffer: Buffer.from("this is plain text, not a png"),
      });
      await screenshotsRegion
        .getByRole("alert")
        .filter({ hasText: "Only PNG, JPEG, and WebP images are supported." })
        .waitFor();
      assert.equal(await screenshotsRegion.locator(".screenshot-card").count(), 0);

      // Corrupt PNG (valid PNG magic bytes but undecodable body) is rejected and revokes its temporary blob URL.
      await screenshotsRegion.locator('input[type="file"]').setInputFiles({
        name: "corrupt.png",
        mimeType: "image/png",
        buffer: Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0xde, 0xad, 0xbe, 0xef]),
      });
      await screenshotsRegion
        .getByRole("alert")
        .filter({ hasText: "Only PNG, JPEG, and WebP images are supported." })
        .waitFor();
      assert.equal(await screenshotsRegion.locator(".screenshot-card").count(), 0);
      const urlCountsAfterCorrupt = await page.evaluate(() => ({
        created: globalThis.__createdBlobUrls.length,
        revoked: globalThis.__revokedBlobUrls.length,
      }));
      assert.equal(urlCountsAfterCorrupt.created, 1);
      assert.equal(urlCountsAfterCorrupt.revoked, 1);

      const pngBytes = Buffer.from(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        "base64"
      );
      await screenshotsRegion.locator('input[type="file"]').setInputFiles({
        name: "attach-test.png",
        mimeType: "image/png",
        buffer: pngBytes,
      });
      const attachedCard = screenshotsRegion.locator(".screenshot-card").first();
      await attachedCard.waitFor();
      assert.equal(await attachedCard.locator(".screenshot-name").textContent(), "attach-test.png");
      await attachedCard.locator("img.screenshot-thumb").waitFor();
      const saveLink = attachedCard.getByRole("link", { name: "Save PNG" });
      assert.equal(await saveLink.getAttribute("download"), "attach-test.png");

      await attachedCard.getByRole("button", { name: "Copy image" }).click();
      await attachedCard.getByRole("status").filter({ hasText: "Copied" }).waitFor();
      assert.deepEqual(await page.evaluate(() => globalThis.__copiedImages), [1]);

      // Paste a second screenshot via window paste event.
      await page.evaluate((b64) => {
        const raw = globalThis.atob(b64);
        const bytes = new Uint8Array(raw.length);
        for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
        const file = new globalThis.File([bytes], "pasted-shot.png", { type: "image/png" });
        const dt = new globalThis.DataTransfer();
        dt.items.add(file);
        const pasteEvent = new globalThis.ClipboardEvent("paste", {
          clipboardData: dt,
          bubbles: true,
          cancelable: true,
        });
        globalThis.dispatchEvent(pasteEvent);
      }, pngBytes.toString("base64"));
      await page.waitForFunction(() => document.querySelectorAll(".screenshot-card").length === 2);

      // Remove first screenshot, confirm its blob URL is revoked, and focus moves to the next card's Remove button.
      await attachedCard.getByRole("button", { name: "Remove", exact: false }).click();
      await page.waitForFunction(() => document.querySelectorAll(".screenshot-card").length === 1);
      assert.equal(await page.evaluate(() => globalThis.__revokedBlobUrls.length), 2);
      const remainingRemove = screenshotsRegion.locator(".screenshot-card").first().getByRole("button", {
        name: "Remove",
        exact: false,
      });
      await remainingRemove.and(page.locator(":focus")).waitFor();

      // Delete the last screenshot card via keyboard (Enter) and assert focus moves to the Attach image button.
      await page.keyboard.press("Enter");
      await page.waitForFunction(() => document.querySelectorAll(".screenshot-card").length === 0);
      assert.equal(await page.evaluate(() => globalThis.__revokedBlobUrls.length), 3);
      const attachButton = screenshotsRegion.getByRole("button", { name: "Attach image", exact: true });
      await attachButton.and(page.locator(":focus")).waitFor();

      // Attach a real JPEG mislabeled as .png (image/png), activate Save PNG, and verify the downloaded
      // file bytes carry a genuine PNG signature and IHDR dimensions matching the source image.
      const jpegWidth = 24;
      const jpegHeight = 16;
      const jpegBytes = Buffer.from(
        await page.evaluate(
          async ({ width, height }) => {
            const canvas = document.createElement("canvas");
            canvas.width = width;
            canvas.height = height;
            const ctx = canvas.getContext("2d");
            if (!ctx) throw new Error("2D canvas context unavailable");
            ctx.fillStyle = "#2b6cb0";
            ctx.fillRect(0, 0, width, height);
            const blob = await new Promise((resolve, reject) => {
              canvas.toBlob(
                (result) => (result ? resolve(result) : reject(new Error("Could not encode JPEG"))),
                "image/jpeg",
                0.9
              );
            });
            return Array.from(new Uint8Array(await blob.arrayBuffer()));
          },
          { width: jpegWidth, height: jpegHeight }
        )
      );
      assert.deepEqual([...jpegBytes.subarray(0, 3)], [0xff, 0xd8, 0xff]);

      await screenshotsRegion.locator('input[type="file"]').setInputFiles({
        name: "mislabeled.png",
        mimeType: "image/png",
        buffer: jpegBytes,
      });
      const mislabeledCard = screenshotsRegion.locator(".screenshot-card").first();
      await mislabeledCard.waitFor();
      assert.equal(await mislabeledCard.locator(".screenshot-name").textContent(), "mislabeled.png");
      const savePngButton = mislabeledCard.getByRole("button", { name: "Save PNG" });
      await savePngButton.waitFor();

      const downloadPromise = page.waitForEvent("download");
      void downloadPromise.catch(() => undefined);
      await savePngButton.click();
      const download = await downloadPromise;
      assert.equal(download.suggestedFilename(), "mislabeled.png");
      const downloadPath = await download.path();
      assert.ok(downloadPath, "Expected Playwright download path for converted PNG");
      const downloadedPng = await readFile(downloadPath);
      assert.ok(downloadedPng.length >= 24, "Expected PNG header and IHDR chunk");
      assert.deepEqual(
        [...downloadedPng.subarray(0, 8)],
        [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a],
        "Downloaded Save PNG bytes must start with PNG magic signature"
      );
      assert.equal(downloadedPng.subarray(12, 16).toString("ascii"), "IHDR");
      assert.equal(downloadedPng.readUInt32BE(16), jpegWidth);
      assert.equal(downloadedPng.readUInt32BE(20), jpegHeight);

      await mislabeledCard.getByRole("button", { name: "Remove", exact: false }).click();
      await page.waitForFunction(() => document.querySelectorAll(".screenshot-card").length === 0);

      // Prepare preview and trigger host-open failure (HTTP 500 open_failed).
      await reportSection.getByRole("button", { name: "Preview report" }).click();
      await reportSection.getByRole("button", { name: "Open a prefilled GitHub issue" }).click();
      await reportSection.getByRole("button", { name: "Open draft on GitHub" }).click();

      const recovery = reportSection.locator(".report-open-recovery");
      await recovery.waitFor();
      await recovery.getByText("Could not launch a browser on this computer.", { exact: false }).waitFor();
      await recovery.getByRole("button", { name: "Copy report text" }).waitFor();
      const newIssueLink = recovery.getByRole("link", { name: "Open new issue on GitHub" });
      assert.equal(
        await newIssueLink.getAttribute("href"),
        "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml"
      );

      // Network-blocked failure (HTTP 403) explains why and links to Network settings.
      openResponse = {
        status: 403,
        json: { error: "External links are blocked by Network mode.", code: "network_disallowed" },
      };
      await reportSection.getByRole("button", { name: "Open a prefilled GitHub issue" }).click();
      await reportSection.getByRole("button", { name: "Open draft on GitHub" }).click();
      await recovery.getByText("Network settings currently block opening GitHub.", { exact: false }).waitFor();
      assert.equal(
        await recovery.getByRole("link", { name: "Open Network settings" }).getAttribute("href"),
        "/next/settings/network"
      );

      // 403 desktop_only preserves the real server reason instead of blaming Network settings.
      openResponse = {
        status: 403,
        json: { error: "This action is only available on this computer.", code: "desktop_only" },
      };
      await reportSection.getByRole("button", { name: "Open a prefilled GitHub issue" }).click();
      await reportSection.getByRole("button", { name: "Open draft on GitHub" }).click();
      await recovery.getByText("This action is only available on this computer.").waitFor(); // locator-guard: dynamic — server error message
      assert.equal(await recovery.getByRole("link", { name: "Open Network settings" }).count(), 0);
      await recovery.getByRole("link", { name: "Open new issue on GitHub" }).waitFor();

      await assertMainFits(page);

      // Demo mode (!installed) omits Report issue from the sidebar and redirects /next/report-issue safely.
      const demoPage = await openPage(t, { viewport: { width: 1280, height: 800 }, locale: "en-US" });
      await demoPage.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      await demoPage.getByRole("heading", { name: "Settings" }).waitFor();
      assert.equal(
        await demoPage
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Report issue" })
          .count(),
        0
      );
      await demoPage.goto(`${url}/next/report-issue`, { waitUntil: "domcontentloaded" });
      await demoPage.waitForFunction(() => globalThis.location.pathname === "/next/");

      // Non-local desktop bridge (!localDesktop && !remote): legacy /next/settings#report-issue
      // redirects cleanly to /next/report-issue, and returnUrl=true opens via window.open(..., "noopener,noreferrer");
      // when window.open returns null, show neutral copy and keep the validated direct recovery link visible.
      const bridgeOrigin = "http://desktop-bridge.test";
      const bridgeDraftUrl =
        "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=Bridge&diagnostics=ok";
      const bridgeRequests = [];
      const bridgePage = await openPage(t, { viewport: { width: 1280, height: 800 }, locale: "en-US" });
      await bridgePage.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
        globalThis.__openedTabs = [];
        globalThis.open = (targetUrl, target, features) => {
          globalThis.__openedTabs.push([targetUrl, target, features]);
          return null;
        };
      });
      await bridgePage.route(`${bridgeOrigin}/**`, async (route) => {
        const reqUrl = route.request().url();
        if (reqUrl.endsWith("/v1/library?include_unlisted=1")) {
          return route.fulfill({ json: { people: [], unassigned: [] } });
        }
        if (reqUrl.includes("/api/next/jobs")) {
          return route.fulfill({ json: { jobs: [] } });
        }
        if (reqUrl.endsWith("/api/next/settings")) {
          return route.fulfill({
            json: {
              ui: "next",
              remote: false,
              workspace: "/fixtures/wgs-extract",
              bundleWorkspace: "/fixtures/app",
              path: "/fixtures/wgs-extract/config.toml",
              target: "/fixtures/wgs-extract/config.toml",
              values: { output_directory: "", temp_directory: "", keep_awake: false },
              network: { mode: "full", consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false },
            },
          });
        }
        if (reqUrl.endsWith("/api/next/problem-report/preview")) {
          return route.fulfill({
            json: {
              id: "bridge-draft-1",
              title: "Bridge",
              description: null,
              diagnostics: "### Environment\n\n- wgsextract: 0.16.1",
              shortened: false,
            },
          });
        }
        if (reqUrl.endsWith("/api/next/problem-report/open")) {
          bridgeRequests.push(route.request().postDataJSON());
          return route.fulfill({ json: { ok: true, url: bridgeDraftUrl } });
        }
        const upstream = reqUrl.replace(bridgeOrigin, url);
        const resp = await route.fetch({ url: upstream });
        return route.fulfill({ response: resp });
      });

      await bridgePage.goto(`${bridgeOrigin}/next/settings#report-issue`, { waitUntil: "domcontentloaded" });
      await bridgePage.waitForFunction(
        () => globalThis.location.pathname === "/next/report-issue" && globalThis.location.hash === ""
      );
      const bridgeReport = bridgePage.locator("#report-issue");
      await bridgeReport.waitFor();
      await bridgeReport.getByRole("button", { name: "Preview report" }).click();
      await bridgeReport.getByRole("button", { name: "Open a prefilled GitHub issue" }).click();
      await bridgeReport.getByRole("button", { name: "Open draft on GitHub" }).click();

      const status = bridgeReport.getByRole("status");
      await status.getByText("If the draft didn’t open in a new tab, open it here.", { exact: false }).waitFor();
      assert.deepEqual(bridgeRequests, [{ id: "bridge-draft-1", confirmed: true, returnUrl: true }]);
      assert.deepEqual(await bridgePage.evaluate(() => globalThis.__openedTabs), [
        [bridgeDraftUrl, "_blank", "noopener,noreferrer"],
      ]);
      assert.equal(await status.getByText("The draft opened in your browser.", { exact: false }).count(), 0);
      const recoveryLink = status.getByRole("link", { name: "Open draft on GitHub" });
      assert.equal(await recoveryLink.isVisible(), true);
      assert.equal(await recoveryLink.getAttribute("href"), bridgeDraftUrl);
      assert.equal(await recoveryLink.getAttribute("rel"), "noopener noreferrer");
    }
  );
});
