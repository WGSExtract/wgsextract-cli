import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { availableParallelism } from "node:os";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;
let sharedGeneStrings;

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withUseTypePage({ viewport = { width: 1024, height: 860 }, guardExternal = false } = {}, fn) {
  const url = sharedUrl;
  const origin = new URL(url).origin;
  const context = await sharedBrowser.newContext({ viewport });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    const outbound = [];
    if (guardExternal) {
      await context.route("**/*", (route) => {
        const target = new URL(route.request().url());
        if (target.origin !== origin) {
          outbound.push(target.href);
          return route.abort();
        }
        return route.continue();
      });
    }
    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    result = await fn({ page, url, outbound });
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
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "Use-type page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) throw new globalThis.AggregateError(teardownErrors, "Use-type page teardown failed");
  return result;
}

async function awaitClockedRequest(
  page,
  url,
  {
    method = "GET",
    pathname,
    matchRequest = () => true,
    trigger = async () => undefined,
    waitForReady = async () => undefined,
    expectedMs,
    label,
  }
) {
  const origin = new URL(url).origin;
  const maxBudgetMs = expectedMs + Math.min(1_000, expectedMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedMs / 2)));
  const isMatch = (request) => {
    const target = new URL(request.url());
    return (
      target.origin === origin && target.pathname === pathname && request.method() === method && matchRequest(request)
    );
  };
  let startedRequest = null;
  const onRequest = (request) => {
    if (!startedRequest && isMatch(request)) startedRequest = request;
  };
  page.on("request", onRequest);
  let clockPaused = false;
  try {
    let startTime;
    for (let leadMs = 10; ; leadMs = Math.min(leadMs * 2, 50)) {
      const now = await page.evaluate(() => Date.now());
      try {
        startTime = now + leadMs;
        clockPaused = true;
        await page.clock.pauseAt(startTime);
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
      }
    }
    await trigger();
    await waitForReady();
    await page.evaluate(
      () => new Promise((resolve) => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve)))
    );
    const deadlineTime = startTime + maxBudgetMs;
    let currentTime = startTime;
    while (!startedRequest && currentTime < deadlineTime) {
      const step = Math.min(tickMs, deadlineTime - currentTime);
      await page.clock.fastForward(step);
      currentTime += step;
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (startedRequest) break;
    }
    if (!startedRequest) {
      const fallback = page.waitForRequest(isMatch, { timeout: 150 });
      void fallback.catch(() => undefined);
      startedRequest = await fallback.catch(() => null);
    }
    assert.ok(startedRequest, `Expected ${label} to start within ${maxBudgetMs}ms of fake time`);
    await page.clock.resume();
    clockPaused = false;
    const settled = await startedRequest.response();
    assert.ok(settled, `Expected response for ${label}`);
    await settled.finished();
    return { request: startedRequest, response: settled };
  } finally {
    if (clockPaused) await page.clock.resume().catch(() => undefined);
    page.off("request", onRequest);
  }
}

const fixtureGene = {
  build: "hg38",
  gene: { symbol: "BRCA1", chrom: "chr17", start: 100, end: 200, locus: "chr17:100-200", source: "RefSeq" },
  transcripts: {
    source: "synthetic RefSeq",
    items: [
      {
        accession: "NM_FIXTURE",
        strand: "-",
        start: 100,
        end: 200,
        cdsStart: 110,
        cdsEnd: 190,
        exons: [[100, 140]],
      },
    ],
  },
  coverage: {
    status: "ok",
    threshold: 20,
    gene: { mean: 10, min: 0, callableFraction: 0.4 },
    bins: [],
    exons: [],
  },
  variants: {
    status: "ok",
    file: "/allowed/calls.vcf.gz",
    annotations: ["clinvar"],
    provenance: [],
    rareAF: 0.01,
    acmgDisclaimer: "",
    total: 0,
    truncated: false,
    rows: [],
  },
  notices: [],
};

const workingCopyLabels = {
  policy: "Working copies",
  policyHelp: "Copy files to local storage while running.",
  auto: "Automatic",
  always: "Always",
  never: "Never",
  folder: "Working copy folder",
  folderHelp: "Local cache folder.",
  folderDefault: "Default",
  sizeCap: "Size cap (GiB)",
  sizeHelp: "Maximum cache size.",
  idleHours: "Idle hours",
};

describe("use-type", { concurrency: SUITE_CONCURRENCY }, () => {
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
      const stringsPromise = readFile(
        new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url),
        "utf8"
      ).then((rawStrings) =>
        Object.fromEntries(
          Array.from(rawStrings.matchAll(/^"gene\.([^"]+)" = ("(?:\\.|[^"\\])*")/gm), ([, key, value]) => [
            key,
            JSON.parse(value),
          ])
        )
      );
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      void stringsPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult, stringsResult] = await Promise.allSettled([
        previewPromise,
        browserPromise,
        stringsPromise,
      ]);
      if (
        previewResult.status === "rejected" ||
        browserResult.status === "rejected" ||
        stringsResult.status === "rejected"
      ) {
        const errors = [previewResult, browserResult, stringsResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "Use-type suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
      sharedGeneStrings = stringsResult.value;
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
    sharedGeneStrings = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Use-type suite teardown failed");
  });

  for (const stayOfflineFirst of [false, true]) {
    test(
      `#2615: first-launch setup lets users self-certify use_type offline (${stayOfflineFirst ? "Stay offline first" : "use_type first"})`,
      { timeout: 45_000 },
      async () => {
        await withUseTypePage(
          { viewport: { width: 1024, height: 860 }, guardExternal: true },
          async ({ page, url, outbound }) => {
            let network = { consent: "pending", mode: "off", detectedCost: "unknown", allowUpdateChecks: true };
            let values = { output_directory: "", temp_directory: "", keep_awake: false, use_type: "personal" };
            const savedPatches = [];

            await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
            await page.route(/\/v1\/library(\?|$)/, (route) =>
              route.fulfill({ json: { people: [], unassigned: [], unlisted: [] } })
            );
            await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
            await page.route("**/api/next/setup", (route) => route.fulfill({ json: { revision: 1, steps: [] } }));
            await page.route("**/api/next/tools", (route) => route.fulfill({ json: { status: "ok", tools: [] } }));
            await page.route("**/api/next/settings", (route) =>
              route.fulfill({
                json: {
                  ui: "next",
                  appVersion: "1.0.0",
                  setupRevision: 1,
                  workspace: "/fixture",
                  bundleWorkspace: "/fixture/app",
                  path: "/fixture/config.toml",
                  target: "/fixture/config.toml",
                  network,
                  values,
                },
              })
            );
            await page.route("**/api/next/settings/save", (route) => {
              const body = route.request().postDataJSON();
              savedPatches.push(body);
              values = { ...values, ...body.values };
              return route.fulfill({ json: { values } });
            });
            await page.route("**/api/network-settings", (route) => {
              const patch = route.request().postDataJSON();
              network = { ...network, ...patch, allowUpdateChecks: false };
              return route.fulfill({ json: network });
            });

            await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
            await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();
            const useTypeGroup = page.getByRole("group", { name: "Intended use" });
            await useTypeGroup.waitFor();
            assert.equal(await useTypeGroup.getByRole("radio", { name: /Personal/ }).isChecked(), true);
            await page.getByText(/your own statement, stays on this computer/).waitFor();

            if (stayOfflineFirst) {
              await page.getByRole("button", { name: "Stay offline" }).click();
              await page.getByRole("link", { name: "Continue to Library" }).waitFor();
              // Intended use stays visible on the setup screen after recording offline consent.
              await useTypeGroup.waitFor();
              await useTypeGroup.getByRole("radio", { name: /Commercial/ }).click();
              await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
            } else {
              await useTypeGroup.getByRole("radio", { name: /Commercial/ }).click();
              await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
              await page.getByRole("button", { name: "Stay offline" }).click();
              await page.getByRole("link", { name: "Continue to Library" }).waitFor();
            }

            assert.equal(savedPatches.length, 1);
            assert.deepEqual(savedPatches[0].values, { use_type: "commercial" });
            assert.equal(values.use_type, "commercial");
            assert.deepEqual(outbound, []);
            await assertMainFits(page);
          }
        );
      }
    );
  }

  test(
    "#2615: pending or failed settings hold use-type-gated actions disabled without blocking unrestricted items",
    { timeout: 45_000 },
    async () => {
      await withUseTypePage({ viewport: { width: 1024, height: 860 } }, async ({ page, url }) => {
        await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
        await page.route(/\/v1\/library(\?|$)/, (route) =>
          route.fulfill({ json: { people: [], unassigned: [], unlisted: [] } })
        );
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
        await page.route("**/api/next/references", (route) =>
          route.fulfill({
            json: {
              status: {
                referenceLibrary: { path: "/fixture/ref", exists: true },
                referenceGenomeLibrary: { available: true },
                genomes: [],
                annotations: {
                  cadd: { hg38: { installed: false }, hg19: { installed: false } },
                  clinvar: { hg38: { installed: false }, hg19: { installed: false } },
                },
                vepCache: { versions: [], path: "/fixture/vep" },
              },
              listing: { genomes: [] },
              removalAllowed: false,
              resourceRemovalAllowed: true,
              downloadsAvailable: true,
            },
          })
        );
        await page.route("**/api/next/settings", (route) =>
          route.fulfill({ status: 500, json: { error: "Could not read settings file." } })
        );

        await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
        const dataTable = page.getByRole("table", { name: "Reference data" });
        await dataTable.waitFor();

        const caddRow = dataTable
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
        await caddRow.getByText("Couldn’t load your intended use. Check Settings before continuing.").waitFor();
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), true); // locator-guard: dynamic — composed reference name and build

        const clinvarRow = dataTable
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "ClinVar", exact: true }) });
        assert.equal(await clinvarRow.getByRole("button", { name: "Install ClinVar" }).isDisabled(), false); // locator-guard: dynamic — composed reference name
      });
    }
  );

  test(
    "#2615: failed settings refresh after a prior personal load fails closed across Reference data and Installed programs",
    { timeout: 45_000 },
    async () => {
      await withUseTypePage({ viewport: { width: 1024, height: 860 } }, async ({ page, url }) => {
        let settingsCalls = 0;
        let savedLang = "en";
        await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
        await page.route(/\/v1\/library(\?|$)/, (route) =>
          route.fulfill({ json: { people: [], unassigned: [], unlisted: [] } })
        );
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
        await page.route("**/api/manifest", (route) =>
          route.fulfill({ json: { localizationCode: savedLang, bundleState: { localizationCode: savedLang } } })
        );
        await page.route("**/api/state/save", (route) => {
          savedLang = route.request().postDataJSON().state.localizationCode ?? "en";
          return route.fulfill({ json: {} });
        });
        await page.route("**/api/next/settings", (route) => {
          settingsCalls += 1;
          if (settingsCalls === 2) {
            return route.fulfill({ status: 500, json: { error: "Could not read settings file." } });
          }
          return route.fulfill({
            json: {
              ui: "next",
              appVersion: "1.0.0",
              setupRevision: 4,
              workspace: "/fixture",
              bundleWorkspace: "/fixture/app",
              path: "/fixture/config.toml",
              target: "/fixture/config.toml",
              network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
              values: { keep_awake: false, use_type: "personal" },
            },
          });
        });
        await page.route("**/api/next/references", (route) =>
          route.fulfill({
            json: {
              status: {
                referenceLibrary: { path: "/fixture/ref", exists: true },
                referenceGenomeLibrary: { available: true },
                genomes: [],
                annotations: {
                  cadd: { hg38: { installed: false }, hg19: { installed: false } },
                  clinvar: { hg38: { installed: false }, hg19: { installed: false } },
                },
                vepCache: { versions: [], path: "/fixture/vep" },
              },
              listing: { genomes: [] },
              removalAllowed: false,
              resourceRemovalAllowed: true,
              downloadsAvailable: true,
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
                  status: "missing",
                  environment: "jartools",
                  canInstall: true,
                  licenseAcceptanceRequired: true,
                  license: {
                    name: "Oxford Nanopore Technologies PLC. Public License Version 2.0",
                    terms: "research purposes only",
                    url: "https://github.com/nanoporetech/dorado/blob/v2.2.0/LICENCE.txt",
                  },
                },
              ],
            },
          })
        );

        // 1. Initial load succeeds with personal -> CADD Install is enabled.
        await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
        const dataTable = page.getByRole("table", { name: "Reference data" });
        await dataTable.waitFor();
        const caddRow = dataTable
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), false); // locator-guard: dynamic — composed reference name and build

        // 2. Trigger a settings refresh that fails (HTTP 500) while cached settings still hold personal.
        await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
        const failedRefresh = page.waitForResponse(
          (response) => response.url().endsWith("/api/next/settings") && response.status() === 500
        );
        void failedRefresh.catch(() => undefined);
        await page.getByRole("combobox", { name: "Language" }).selectOption("");
        await failedRefresh;
        assert.equal(settingsCalls, 2);

        // 3. Gated CADD download and Dorado install must now fail closed (disabled) while ClinVar stays enabled.
        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Reference data" })
          .click();
        await caddRow.getByText("Couldn’t load your intended use. Check Settings before continuing.").waitFor();
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), true); // locator-guard: dynamic — composed reference name and build
        const clinvarRow = dataTable
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "ClinVar", exact: true }) });
        assert.equal(await clinvarRow.getByRole("button", { name: "Install ClinVar" }).isDisabled(), false); // locator-guard: dynamic — composed reference name

        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Installed programs" })
          .click();
        const doradoRow = page
          .getByRole("table", { name: "Required and optional programs" })
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "dorado", exact: true }) }); // locator-guard: dynamic — fixture program name
        await doradoRow
          .getByText("Couldn’t load your intended use. Check Settings before continuing.")
          .first()
          .waitFor();
        await doradoRow.getByText("Review license for dorado", { exact: true }).click();
        assert.equal(
          await page
            .locator("#tool-dorado-install-disclosure")
            .getByRole("button", { name: "Accept license and install" })
            .isDisabled(),
          true
        );

        // 4. Settings prioritizes the failed-load Try again notice over stale cached settings and restores gates on recovery.
        await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
        const retryButton = page.getByRole("button", { name: "Try again" });
        await retryButton.waitFor();
        const recoveredRefresh = page.waitForResponse(
          (response) => response.url().endsWith("/api/next/settings") && response.status() === 200
        );
        void recoveredRefresh.catch(() => undefined);
        await retryButton.click();
        await recoveredRefresh;
        assert.equal(settingsCalls, 3);
        await page.getByRole("heading", { name: "Intended use" }).waitFor();

        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Reference data" })
          .click();
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), false); // locator-guard: dynamic — composed reference name and build
        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Installed programs" })
          .click();
        await doradoRow.getByText("Review license for dorado", { exact: true }).click();
        assert.equal(
          await page
            .locator("#tool-dorado-install-disclosure")
            .getByRole("button", { name: "Accept license and install" })
            .isDisabled(),
          false
        );
      });
    }
  );

  test(
    "#2615: explicitly blank use_type fails closed with no radio selected and can be repaired by clicking Personal",
    { timeout: 45_000 },
    async () => {
      await withUseTypePage({ viewport: { width: 1024, height: 860 } }, async ({ page, url }) => {
        let values = { keep_awake: false, use_type: "   " };
        const saved = [];
        await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
        await page.route(/\/v1\/library(\?|$)/, (route) =>
          route.fulfill({ json: { people: [], unassigned: [], unlisted: [] } })
        );
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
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
              network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
              values,
            },
          })
        );
        await page.route("**/api/next/settings/save", (route) => {
          const body = route.request().postDataJSON();
          saved.push(body);
          values = { ...values, ...body.values };
          return route.fulfill({ json: { values } });
        });
        await page.route("**/api/next/references", (route) =>
          route.fulfill({
            json: {
              status: {
                referenceLibrary: { path: "/fixture/ref", exists: true },
                referenceGenomeLibrary: { available: true },
                genomes: [],
                annotations: { cadd: { hg38: { installed: false } } },
                vepCache: { versions: [], path: "/fixture/vep" },
              },
              listing: { genomes: [] },
              removalAllowed: false,
              resourceRemovalAllowed: true,
              downloadsAvailable: true,
            },
          })
        );

        await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
        const group = page.getByRole("group", { name: "Intended use" });
        await group.waitFor();
        // Explicitly present blank/whitespace use_type selects NO radio and warns the user.
        assert.equal(await group.getByRole("radio", { name: /Personal/ }).isChecked(), false);
        assert.equal(await group.getByRole("radio", { name: /Academic/ }).isChecked(), false);
        assert.equal(await group.getByRole("radio", { name: /Commercial/ }).isChecked(), false);
        await page.getByRole("alert").filter({ hasText: "Couldn’t load your intended use." }).waitFor();

        // While invalid, CADD download fails closed.
        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Reference data" })
          .click();
        const caddRow = page
          .getByRole("table", { name: "Reference data" })
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), true); // locator-guard: dynamic — composed reference name and build

        // Clicking Personal repairs the invalid setting and unlocks CADD immediately in-app.
        await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
        await group.getByRole("radio", { name: /Personal/ }).click();
        await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
        assert.equal(saved.length, 1);
        assert.deepEqual(saved[0].values, { use_type: "personal" });
        assert.equal(await group.getByRole("radio", { name: /Personal/ }).isChecked(), true);

        await page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name: "Reference data" })
          .click();
        assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), false); // locator-guard: dynamic — composed reference name and build
      });
    }
  );

  test(
    "#2615: Settings preserves unsaved edits, gates commercial downloads/tools/defaults/guided/Clair3/gene.iobio, opens licence URLs offline-safely, and re-enables in-app",
    { timeout: 60_000 },
    async () => {
      const geneStrings = sharedGeneStrings;
      const network = { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false };
      const personId = "first";
      const bamFile = {
        id: "b".repeat(64),
        name: "reads.bam",
        kind: "BAM",
        tag: "BAM",
        path: "/allowed/reads.bam",
        location: "/allowed/reads.bam",
        size_bytes: 200,
        status: "ready",
        readiness: { index: "present", coordinate_sorted: true },
      };
      const vcfFile = {
        id: "c".repeat(64),
        name: "calls.vcf.gz",
        kind: "VCF",
        tag: "VCF",
        path: "/allowed/calls.vcf.gz",
        location: "/allowed/calls.vcf.gz",
        size_bytes: 100,
        status: "ready",
      };
      const opsList = [
        { op: "annotate/cadd", kind: "job", summary: "CADD" },
        { op: "annotate/chain", kind: "job", summary: "Annotation chain" },
        { op: "annotate/clinvar", kind: "job", summary: "ClinVar" },
        { op: "annotate/pharmgkb", kind: "job", summary: "PharmGKB" },
        { op: "call/small", kind: "job", summary: "Small variants" },
        { op: "health/acmg", kind: "job", summary: "ACMG" },
        { op: "health/cyp2d6", kind: "job", summary: "CYP2D6" },
        { op: "health/hla", kind: "job", summary: "HLA" },
        { op: "health/pgs", kind: "job", summary: "PGS" },
        { op: "lineage/mt", kind: "job", summary: "mtDNA" },
        { op: "lineage/y", kind: "job", summary: "Y-DNA" },
        { op: "reads/basecall", kind: "job", summary: "Basecall" },
      ];
      const schemas = {
        "annotate/cadd": {
          certification: "Tested",
          command: "fixture",
          op: "annotate/cadd",
          kind: "job",
          summary: "CADD",
          params: {
            type: "object",
            required: ["input"],
            properties: { input: { type: "string", format: "path" } },
          },
        },
        "annotate/chain": {
          certification: "Tested",
          command: "fixture",
          op: "annotate/chain",
          kind: "job",
          summary: "Annotation chain",
          params: {
            type: "object",
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              annotations: { type: "string", default: "clinvar,revel,alphamissense" },
            },
          },
        },
        "call/small": {
          certification: "Tested",
          command: "fixture",
          op: "call/small",
          kind: "job",
          summary: "Small variants",
          params: {
            type: "object",
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              caller: { type: "string", enum: ["bcftools", "clair3"], default: "clair3" },
              model: { type: "string" },
            },
          },
        },
        // Production-shaped free-text lineage/mt.tree field (accepts comma-separated tree IDs).
        "lineage/mt": {
          certification: "Tested",
          command: "fixture",
          op: "lineage/mt",
          kind: "job",
          summary: "mtDNA",
          params: {
            type: "object",
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              tree: { type: "string" },
            },
          },
        },
        "lineage/y": {
          certification: "Tested",
          command: "fixture",
          op: "lineage/y",
          kind: "job",
          summary: "Y-DNA",
          params: {
            type: "object",
            required: ["input"],
            properties: { input: { type: "string", format: "path" } },
          },
        },
        "health/pgs": {
          certification: "Tested",
          command: "fixture",
          op: "health/pgs",
          kind: "job",
          summary: "PGS",
          params: {
            type: "object",
            required: ["input"],
            properties: {
              input: { type: "string", format: "path" },
              pgs_id: { type: "string" },
            },
          },
        },
        "reads/basecall": {
          certification: "Tested",
          command: "fixture",
          op: "reads/basecall",
          kind: "job",
          summary: "Basecall",
          params: {
            type: "object",
            required: ["input"],
            properties: { input: { type: "string", format: "path" } },
          },
        },
      };

      async function installCommercialRoutes(page, initialUseType) {
        let values = {
          output_directory: "",
          temp_directory: "",
          keep_awake: false,
          server_max_jobs: 1,
          working_copies: "auto",
          working_copy_dir: "",
          working_copy_max_size: 25,
          working_copy_idle_hours: 24,
          use_type: initialUseType,
        };
        const openedDocs = [];
        const iobioCalls = [];

        await page.route("**/api/docs/open", (route) => {
          openedDocs.push(route.request().postDataJSON());
          return route.fulfill({ json: { ok: true } });
        });
        await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
        await page.route(/\/v1\/library(\?|$)/, (route) =>
          route.fulfill({
            json: {
              people: [{ id: personId, name: "First person", files: [bamFile, vcfFile] }],
              unassigned: [],
              unlisted: [],
            },
          })
        );
        await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { geneStrings } } }));
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
        await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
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
              workingCopyLabels,
              network,
              values,
            },
          })
        );
        await page.route("**/api/next/settings/save", (route) => {
          const body = route.request().postDataJSON();
          values = { ...values, ...body.values };
          return route.fulfill({ json: { values } });
        });
        await page.route("**/api/next/references", (route) =>
          route.fulfill({
            json: {
              status: {
                referenceLibrary: { path: "/fixture/ref", exists: true },
                referenceGenomeLibrary: { available: true },
                genomes: [],
                annotations: {
                  cadd: { hg38: { installed: false }, hg19: { installed: false } },
                  revel: { hg38: { installed: false }, hg19: { installed: false } },
                  spliceai: { hg38: { installed: false }, hg19: { installed: false } },
                  pharmgkb: { hg38: { installed: false } },
                  clinvar: { hg38: { installed: false }, hg19: { installed: false } },
                  alphamissense: { hg38: { installed: false }, hg19: { installed: false } },
                },
                managedResources: { hg38: { dbsnp: "missing" }, hg19: { dbsnp: "missing" } },
                bootstrap: { installed: false, availableVersion: "1.0" },
                vepCache: { versions: [], path: "/fixture/vep" },
              },
              listing: { genomes: [] },
              removalAllowed: false,
              resourceRemovalAllowed: true,
              downloadsAvailable: true,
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
                  status: "missing",
                  environment: "jartools",
                  canInstall: true,
                  licenseAcceptanceRequired: true,
                  license: {
                    name: "Oxford Nanopore Technologies PLC. Public License Version 2.0",
                    terms: "research purposes only",
                    url: "https://github.com/nanoporetech/dorado/blob/v2.2.0/LICENCE.txt",
                  },
                },
                {
                  name: "vep",
                  group: "optional",
                  status: "missing",
                  environment: "vep",
                  canInstall: true,
                },
              ],
            },
          })
        );
        await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: opsList } }));
        await page.route(/\/v1\/ops\/.+/, (route) => {
          const op = decodeURIComponent(new URL(route.request().url()).pathname.replace(/^\/v1\/ops\//, ""));
          return route.fulfill({
            json: schemas[op] ?? {
              certification: "Tested",
              command: "fixture",
              op,
              kind: "job",
              summary: op,
              params: { type: "object", properties: {} },
            },
          });
        });
        await page.route("**/v1/estimate", (route) =>
          route.fulfill({
            json: {
              ready: true,
              diagnostics: [],
              steps: [],
              output_bytes: null,
              temp_bytes: null,
              memory_bytes: null,
              download_bytes: null,
              uncertainty: [],
            },
          })
        );
        await page.route("**/v1/system", (route) =>
          route.fulfill({ json: { architecture: null, logical_cpus: 4, memory_bytes: 16e9, gpu: null } })
        );
        await page.route("**/api/gene/open", (route) => route.fulfill({ json: { document: fixtureGene } }));
        await page.route("**/api/gene/iobio/open", (route) => {
          iobioCalls.push(route.request().postDataJSON());
          return route.fulfill({ json: { ok: true } });
        });

        return { getValues: () => values, openedDocs, iobioCalls };
      }

      await runConcurrent([
        // Main in-app personal -> commercial -> personal continuity flow (Steps 1, 2, 3, 5, 9, 10).
        withUseTypePage(
          { viewport: { width: 1100, height: 900 }, guardExternal: true },
          async ({ page, url, outbound }) => {
            const { getValues, openedDocs, iobioCalls } = await installCommercialRoutes(page, "personal");

            // 1. Settings: edit unrelated fields, then switch use_type to commercial without discarding unsaved edits.
            await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
            const saveSettings = page.getByRole("button", { name: "Save settings" });
            assert.equal(await saveSettings.isDisabled(), true);
            const keepAwake = page.getByRole("checkbox", { name: /keep this computer awake/i });
            const concurrency = page.getByRole("spinbutton", { name: /concurrent analysis jobs/i });
            await keepAwake.check();
            await concurrency.fill("3");
            await page.locator("#storage-title").click();
            const sizeCap = page.locator("#storage-cap");
            const idleHours = page.locator("#storage-idle");
            await sizeCap.fill("40");
            await idleHours.fill("72");
            assert.equal(await saveSettings.isDisabled(), false);

            const useTypeGroup = page.getByRole("group", { name: "Intended use" });
            await useTypeGroup.getByRole("radio", { name: /Commercial/ }).click();
            await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
            assert.equal(getValues().use_type, "commercial");
            // All unsaved edits stay intact after saving use_type.
            assert.equal(await keepAwake.isChecked(), true);
            assert.equal(await concurrency.inputValue(), "3");
            assert.equal(await sizeCap.inputValue(), "40");
            assert.equal(await idleHours.inputValue(), "72");
            assert.equal(await saveSettings.isDisabled(), false);

            // 2. References / Data: restricted datasets disabled with actionable offline-safe licence URL; unrestricted enabled.
            await page
              .getByRole("navigation", { name: "WGS Extract" })
              .getByRole("link", { name: "Reference data" })
              .click();
            const dataTable = page.getByRole("table", { name: "Reference data" });
            await dataTable.waitFor();

            const caddRow = dataTable
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
            await caddRow.getByText("Unavailable for commercial use.").waitFor();
            assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), true); // locator-guard: dynamic — composed reference name and build
            // Actionable licence terms link opens through desktop /api/docs/open with zero direct outbound fetches.
            const caddTermsBtn = caddRow.getByRole("button", { name: "https://cadd.gs.washington.edu/license" }); // locator-guard: dynamic — policy licence URL
            const docResponsePromise = page.waitForResponse((response) => response.url().endsWith("/api/docs/open"));
            void docResponsePromise.catch(() => undefined);
            await caddTermsBtn.click();
            const docResponse = await docResponsePromise;
            assert.equal(docResponse.ok(), true);
            assert.deepEqual(docResponse.request().postDataJSON(), { url: "https://cadd.gs.washington.edu/license" });
            assert.deepEqual(openedDocs, [{ url: "https://cadd.gs.washington.edu/license" }]);

            const clinvarRow = dataTable
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "ClinVar", exact: true }) });
            assert.equal(await clinvarRow.getByRole("button", { name: "Install ClinVar" }).isDisabled(), false); // locator-guard: dynamic — composed reference name
            const bootstrapRow = dataTable
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "Starter reference files", exact: true }) });
            assert.equal(
              await bootstrapRow.getByRole("button", { name: "Install Starter reference files…" }).isDisabled(), // locator-guard: dynamic — composed reference name
              false
            );
            await assertMainFits(page);

            // 3. Installed programs: Dorado install disabled with ONT Public License + URL; VEP enabled.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
            await page.getByRole("link", { name: "Manage installed programs" }).click();
            const programsTable = page.getByRole("table", { name: "Required and optional programs" });
            const doradoRow = programsTable
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "dorado", exact: true }) }); // locator-guard: dynamic — fixture program name
            await doradoRow.getByText("Unavailable for commercial use.").first().waitFor();
            await doradoRow.getByText("Review license for dorado", { exact: true }).click();
            assert.equal(
              await page
                .locator("#tool-dorado-install-disclosure")
                .getByRole("button", { name: "Accept license and install" })
                .isDisabled(),
              true
            );

            // 5. Combined scores checklist: restricted scores disabled; unrestricted enabled.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Annotate variants/ }).click();
            await page
              .getByRole("navigation", { name: "Choose what to do" })
              .getByRole("link", { name: /Frequencies and scores/ })
              .click();
            const scoresGroup = page.getByRole("group", { name: "Which scores" });
            await scoresGroup.waitFor();
            assert.equal(await scoresGroup.getByRole("checkbox", { name: /CADD/ }).isDisabled(), true);
            assert.equal(await scoresGroup.getByRole("checkbox", { name: /REVEL/ }).isDisabled(), true);
            assert.equal(await scoresGroup.getByRole("checkbox", { name: /SpliceAI/ }).isDisabled(), true);
            assert.equal(await scoresGroup.getByRole("checkbox", { name: /AlphaMissense/ }).isDisabled(), false);

            // 9. Gene page (in-app navigation): gene.iobio button disabled with licence summary & link.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Look up a gene or variant/ }).click();
            await page.getByLabel("Gene symbol").fill("BRCA1");
            await page.getByRole("button", { name: "Show gene", exact: true }).click();
            await page.getByRole("heading", { name: /BRCA1 on hg38/ }).waitFor();
            const iobioBtn = page.getByRole("button", { name: /Open external gene\.iobio site/ });
            assert.equal(await iobioBtn.isDisabled(), true);
            await page.getByText("Unavailable for commercial use.").waitFor();
            await page.getByRole("button", { name: "https://gene.iobio.io/" }).waitFor(); // locator-guard: dynamic — policy licence URL
            assert.deepEqual(iobioCalls, []);

            // 10. In-app switch-back (commercial -> personal) re-enables CADD, Dorado, Scores checkboxes, and gene.iobio WITHOUT reload!
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
            await page
              .getByRole("group", { name: "Intended use" })
              .getByRole("radio", { name: /Personal/ })
              .click();
            await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
            assert.equal(getValues().use_type, "personal");

            // Revisit Reference data in-app -> CADD Install enabled!
            await page
              .getByRole("navigation", { name: "WGS Extract" })
              .getByRole("link", { name: "Reference data" })
              .click();
            const caddPersonal = page
              .getByRole("table", { name: "Reference data" })
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
            await caddPersonal.waitFor();
            assert.equal(await caddPersonal.getByText("Unavailable for commercial use.").count(), 0);
            assert.equal(
              await caddPersonal.getByRole("button", { name: "Install CADD · Build 38" }).isDisabled(), // locator-guard: dynamic — fixture-derived name, path or reference build label
              false
            );

            // Revisit Installed programs in-app -> Dorado install enabled!
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
            await page.getByRole("link", { name: "Manage installed programs" }).click();
            const doradoPersonal = page
              .getByRole("table", { name: "Required and optional programs" })
              .getByRole("row")
              .filter({ has: page.getByRole("rowheader", { name: "dorado", exact: true }) }); // locator-guard: dynamic — fixture program name
            await doradoPersonal.getByText("Review license for dorado", { exact: true }).click();
            assert.equal(
              await page
                .locator("#tool-dorado-install-disclosure")
                .getByRole("button", { name: "Accept license and install" })
                .isDisabled(),
              false
            );

            // Revisit Scores tool options in-app -> CADD/REVEL/SpliceAI checkboxes enabled!
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Annotate variants/ }).click();
            await page
              .getByRole("navigation", { name: "Choose what to do" })
              .getByRole("link", { name: /Frequencies and scores/ })
              .click();
            const scoresPersonal = page.getByRole("group", { name: "Which scores" });
            await scoresPersonal.waitFor();
            assert.equal(await scoresPersonal.getByRole("checkbox", { name: /CADD/ }).isDisabled(), false);
            assert.equal(await scoresPersonal.getByRole("checkbox", { name: /REVEL/ }).isDisabled(), false);

            // Revisit Gene page in-app -> gene.iobio button enabled!
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Look up a gene or variant/ }).click();
            await page.getByRole("heading", { name: /BRCA1 on hg38/ }).waitFor();
            assert.equal(
              await page.getByRole("button", { name: /Open external gene\.iobio site/ }).isDisabled(),
              false
            );
            assert.deepEqual(outbound, []);
          }
        ),

        // Concurrent commercial task-gate checks (Steps 4, 6, 7 & 8) after switching personal -> commercial in-app.
        withUseTypePage(
          { viewport: { width: 1100, height: 900 }, guardExternal: true },
          async ({ page, url, outbound }) => {
            const { getValues } = await installCommercialRoutes(page, "personal");
            await page.clock.install();

            // Switch use_type from personal to commercial in-app without reloading before opening task forms.
            await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
            await page
              .getByRole("group", { name: "Intended use" })
              .getByRole("radio", { name: /Commercial/ })
              .click();
            await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
            assert.equal(getValues().use_type, "commercial");

            // 4. Untouched schema default (Annotation chain includes REVEL) blocks until REVEL is removed!
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Annotation chain/ }).click();
            await page.getByRole("button", { name: "https://sites.google.com/site/revelgenomics/" }).first().waitFor(); // locator-guard: dynamic — policy licence URL
            assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);
            await page.getByRole("button", { name: "Remove REVEL" }).click(); // locator-guard: dynamic — composed step label
            assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), false);

            // 6. Clair3 pinned Rerio model (name, POSIX path, Windows path) vs unrestricted ONT directory.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Find variants/ }).click();
            await page
              .getByRole("navigation", { name: "Choose what to do" })
              .getByRole("link", { name: /Clair3/ })
              .click();
            const modelInput = page.locator("#tool-field-model");
            const rerioTermsBtn = page.getByRole("button", {
              name: "https://github.com/nanoporetech/rerio/blob/master/LICENSE.txt", // locator-guard: dynamic — policy licence URL
            });
            await modelInput.waitFor();
            assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), false);
            for (const restrictedModel of [
              "r1041_e82_400bps_sup_v500",
              "/models/r1041_e82_400bps_sup_v500",
              "C:\\models\\r1041_e82_400bps_sup_v500\\",
            ]) {
              await modelInput.fill(restrictedModel);
              await rerioTermsBtn.waitFor();
              assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);
            }
            await modelInput.fill("/models/ont");
            await rerioTermsBtn.waitFor({ state: "detached" });
            assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), false);

            // 7. Guided maternal-line analysis with production-shaped free-text lineage/mt.tree input.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Haplogroups and Ancestral Roots/ }).click();
            await page.getByRole("region", { name: "Source file" }).getByRole("textbox").fill("/allowed/reads.bam");
            await page.getByText("All options", { exact: true }).click();
            await page.getByLabel("Choose what to do").selectOption("lineage/mt");
            await page.locator("summary", { hasText: "Other tree IDs" }).click();
            const guidedTree = page.locator('input[id$="tool-field-tree-custom"]');
            await guidedTree.waitFor();
            const mitotreeLicenseBtn = page.locator(".field-restriction").getByRole("button", {
              name: "https://github.com/genebygene/mitotree/blob/main/LICENSE", // locator-guard: dynamic — policy licence URL
            });
            await guidedTree.fill("phylotree-fu-rcrs, mitotree-rcrs");
            await mitotreeLicenseBtn.waitFor();
            const mtRunBtn = page.getByRole("button", { name: "Find mtDNA haplogroup" });
            assert.equal(await mtRunBtn.isDisabled(), true);
            await awaitClockedRequest(page, url, {
              method: "POST",
              pathname: "/v1/estimate",
              matchRequest: (request) => {
                const body = request.postDataJSON();
                return body?.op === "lineage/mt" && body?.params?.tree === "phylotree-fu-rcrs";
              },
              trigger: () => guidedTree.fill("phylotree-fu-rcrs"),
              waitForReady: () => mitotreeLicenseBtn.waitFor({ state: "detached" }),
              expectedMs: 400,
              label: "guided lineage/mt debounced estimate",
            });
            await mtRunBtn.and(page.locator(":enabled")).waitFor();

            // 8. Restricted PGS Catalog score (academic-only PGS000027) blocks under commercial.
            await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Tasks" }).click();
            await page.getByRole("link", { name: /Polygenic scores/ }).click();
            await page.locator("#tool-field-pgs_id").fill("PGS000027");
            await page
              .getByRole("button", { name: "https://www.pgscatalog.org/rest/score/PGS000027/" }) // locator-guard: dynamic — policy licence URL
              .waitFor();
            assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);
            assert.deepEqual(outbound, []);
          }
        ),
      ]);
    }
  );
});
