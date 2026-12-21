import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { availableParallelism } from "node:os";
import { fileURLToPath } from "node:url";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4/", import.meta.url));
const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;

async function openPage(t, options = {}) {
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
    if (errors.length > 1) throw new AggregateError(errors, "References page teardown failed");
  });
  page = await context.newPage();
  return page;
}

async function assertMenuInViewport(page) {
  const menu = page.getByRole("menu");
  await menu.waitFor();
  const metrics = await menu.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    const point = { x: bounds.right - 4, y: bounds.bottom - 4 };
    return {
      left: bounds.left,
      right: bounds.right,
      top: bounds.top,
      bottom: bounds.bottom,
      width: globalThis.innerWidth,
      height: globalThis.innerHeight,
      topLayer: element.matches(":popover-open"),
      visibleAtEdge: element.contains(document.elementFromPoint(point.x, point.y)),
    };
  });
  assert.equal(metrics.topLayer, true);
  assert.equal(metrics.visibleAtEdge, true, "Table scroll regions must not clip the menu");
  assert.ok(metrics.left >= 8 && metrics.top >= 8);
  assert.ok(metrics.right <= metrics.width - 8 && metrics.bottom <= metrics.height - 8);
}

async function referenceAction(scope, name) {
  const item = scope.getByRole("menuitem", { name, exact: true, includeHidden: true });
  if (!(await item.isVisible())) {
    await item.locator("xpath=ancestor::details[contains(@class, 'action-menu')]/summary").click();
  }
  return item;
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

describe("references", { concurrency: SUITE_CONCURRENCY }, () => {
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
        throw errors.length === 1 ? errors[0] : new AggregateError(errors, "References suite setup failed");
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
    if (errors.length > 1) throw new AggregateError(errors, "References suite teardown failed");
  });

  test("Datasets opens offline and still requires download consent", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 1000, height: 820 } });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/references/examples", (route) =>
      route.fulfill({
        json: {
          testGenome: { status: "missing", path: "/fixtures/datasets/mini" },
          downloadsAvailable: true,
          examples: [
            { id: "large", label: "Large example", type: "FASTQ", size: "Whole genome", files: 2, tags: ["pacbio"] },
            { id: "tiny", label: "Tiny example", type: "VCF", size: "Small chromosome", files: 1, tags: ["vcf"] },
          ],
        },
      })
    );
    await page.route("**/api/next/references/resource", (route) =>
      route.fulfill({ json: { checked: { status: "missing" } } })
    );
    let approved = false;
    let offered = false;
    let stopped = false;
    await page.route("**/api/next/jobs?*", (route) =>
      route.fulfill({
        json: {
          jobs:
            approved && !stopped
              ? [
                  {
                    id: "bulk-fixture",
                    op: "library/examples",
                    params: { download: true },
                    status: "running",
                    lane: "download",
                    progress: { fraction: 0.5, bytes_done: 1_000_000, bytes_total: 2_000_000, eta_s: 42 },
                    created: "2026-01-01T00:00:00Z",
                  },
                ]
              : [],
        },
      })
    );
    await page.route("**/api/next/jobs/bulk-fixture/events", (route) =>
      route.fulfill({ contentType: "text/event-stream", body: "" })
    );
    await page.route("**/api/next/jobs/bulk-fixture", (route) => {
      assert.equal(route.request().method(), "DELETE");
      stopped = true;
      return route.fulfill({ json: { status: "cancelled" } });
    });
    await page.route("**/api/next/references/download", (route) => {
      const payload = route.request().postDataJSON();
      assert.equal(payload.kind, "example-tag");
      assert.equal(payload.id, "pacbio");
      assert.deepEqual(payload.options, { method: "aspera", aspera_key: "/fixtures/key", force: true });
      offered = true;
      if (payload.approval) {
        approved = true;
        return route.fulfill({ json: { job: { id: "bulk-fixture" } } });
      }
      return route.fulfill({
        json: {
          consent: {
            mode: "low",
            approval: "fixture-consent",
            origins: ["fasp://fixtures.invalid"],
            files: ["example.fastq.gz"],
            folders: ["/fixtures/datasets"],
            downloadBytes: 9_500_000_000,
          },
        },
      });
    });
    await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
    await page.getByRole("button", { name: "View", exact: true }).click();
    const browse = page.getByRole("menuitem", { name: "Browse datasets" });
    await browse.click();
    await page.getByRole("link", { name: "Back to reference data" }).click();
    await page.waitForURL(/\/next\/references\/data$/);
    await page.getByRole("button", { name: "View", exact: true }).click();
    await browse.click();
    assert.equal(offered, false);
    const testGenome = page.getByRole("region", { name: "Small test genome" });
    await testGenome.getByRole("button", { name: "Check test genome" }).click();
    await testGenome.getByRole("status").filter({ hasText: "Not installed." }).waitFor();
    assert.equal(offered, false);
    await page.getByLabel("Filter by tag").selectOption("pacbio");
    assert.equal(await page.getByRole("row", { name: /Tiny example/ }).count(), 0);
    await page.getByLabel("Transfer method").selectOption("aspera");
    await page.getByLabel("Aspera private key path (optional)").fill("/fixtures/key");
    await page.getByLabel("Replace existing files").check();
    await page.getByRole("button", { name: /Review public examples tagged pacbio/i }).click();
    const consent = page.getByRole("dialog", { name: "Download Public examples tagged pacbio?" });
    await consent.getByText("fasp://fixtures.invalid", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
    assert.match(await consent.innerText(), /9\.5 GB|whole-genome/i);
    assert.match(await consent.innerText(), /Existing copies and partial downloads/);
    assert.equal(approved, false);
    const downloadApproval = await waitForApiResponse(page, url, "/api/next/references/download", () =>
      consent.getByRole("button", { name: "Allow and download" }).click()
    );
    assert.equal(downloadApproval.ok(), true);
    await consent.waitFor({ state: "hidden" });
    assert.equal(approved, true);
    const transfer = page.getByRole("region", { name: "Active downloads" });
    await transfer.getByRole("progressbar").waitFor();
    assert.match(await transfer.innerText(), /1 MB.*2 MB/);
    await transfer.getByRole("button", { name: "Stop job…" }).click();
    assert.equal(stopped, false);
    await page.getByRole("dialog", { name: "Stop this download?" }).getByRole("button", { name: "Stop job" }).click();
    await transfer.waitFor({ state: "hidden" });
    assert.equal(stopped, true);
    await assertMainFits(page);
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/datasets.png`, fullPage: true });
  });

  test("Reference data can verify a build and refuses removal until confirmed", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { available: true },
            genomes: [],
            annotations: {},
            managedResources: { hg38: { dbsnp: "installed" }, hg19: { dbsnp: "unindexed" } },
            bootstrap: { installedVersion: "1.0", availableVersion: "2.0", updateAvailable: true },
            vepCache: { versions: ["116_GRCh38"], states: { "116_GRCh38": "installed" }, path: "/fixtures/vep" },
          },
          listing: { genomes: [] },
          removalAllowed: false,
          resourceRemovalAllowed: true,
          downloadsAvailable: true,
        },
      })
    );
    let removed = false;
    let verificationCalls = 0;
    const verification = Promise.withResolvers();
    t.after(() => verification.resolve());
    await page.route("**/api/next/references/resource", async (route) => {
      const payload = route.request().postDataJSON();
      assert.equal(payload.resource, "dbsnp");
      assert.deepEqual(payload.options, { build: "hg38" });
      if (payload.action === "verify") {
        if (++verificationCalls > 1) return route.fulfill({ status: 500 });
        await verification.promise;
        return route.fulfill({ json: { job: { id: "verify-dbsnp" } } });
      }
      assert.equal(payload.confirmed, true);
      removed = true;
      return route.fulfill({ json: { job: { id: "remove-fixture" } } });
    });
    await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
    const data = page.getByRole("table", { name: "Reference data" });
    await data
      .getByRole("row", { name: /Starter reference files/ })
      .locator("details.row-details > summary")
      .click();
    await data.getByText(/Update available: 1\.0/).waitFor();
    await data.getByText("Needs indexes", { exact: true }).waitFor();
    await data.getByRole("rowheader", { name: "VEP cache" }).locator("details.row-details > summary").click();
    await data.getByRole("rowheader", { name: "VEP cache" }).getByText("116_GRCh38 · Installed").waitFor(); // locator-guard: dynamic — fixture-derived reference label
    await data.getByText("Manage VEP cache", { exact: true }).click();
    await data.getByRole("button", { name: "116_GRCh38 · Installed" }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
    assert.equal(await data.getByRole("menuitem", { name: "Verify dbSNP common rsIDs · Build 38" }).count(), 0); // locator-guard: dynamic — fixture-derived name, path or reference build label
    const dbsnpRow = data.getByRole("row", { name: /dbSNP common rsIDs · Build 38/ });
    const actions = dbsnpRow.getByRole("button", { name: "Actions for dbSNP common rsIDs · Build 38" }); // locator-guard: dynamic — fixture-derived name, path or reference build label
    await actions.focus();
    await page.keyboard.press("Enter");
    await assertMenuInViewport(page);
    const verify = dbsnpRow.getByRole("menuitem", { name: "Verify dbSNP common rsIDs · Build 38", exact: true }); // locator-guard: dynamic — fixture-derived name, path or reference build label
    await verify.waitFor();
    assert.equal(await verify.evaluate((element) => element === document.activeElement), true);
    await page.keyboard.press("Enter");
    await page.getByRole("menu").waitFor({ state: "hidden" });
    assert.equal(await actions.evaluate((element) => element === document.activeElement), true);
    assert.equal(await dbsnpRow.getByRole("link", { name: "View job result" }).count(), 0);
    await dbsnpRow.getByRole("status").filter({ hasText: "Checking…" }).waitFor();
    verification.resolve();
    const result = dbsnpRow.getByRole("link", { name: "View job result" });
    await result.waitFor();
    assert.equal(await result.getAttribute("href"), "/next/jobs/verify-dbsnp");
    await page.keyboard.press("Tab");
    assert.equal(await result.evaluate((element) => element === document.activeElement), true);
    await (await referenceAction(dbsnpRow, "Verify dbSNP common rsIDs · Build 38")).click();
    await dbsnpRow.getByRole("alert").waitFor();
    assert.notEqual((await dbsnpRow.getByRole("alert").innerText()).trim(), "");
    assert.equal(await dbsnpRow.getByText("Checking…", { exact: true }).count(), 0);
    assert.equal(await page.getByRole("menu").count(), 0);
    const remove = await referenceAction(data, "Remove dbSNP common rsIDs · Build 38"); // locator-guard: dynamic — composed reference name and build
    await remove.click();
    const dialog = page.getByRole("dialog", { name: "Remove dbSNP common rsIDs · Build 38?" }); // locator-guard: dynamic — composed reference name and build
    await dialog.getByRole("button", { name: "Keep it" }).focus();
    await page.keyboard.press("Tab");
    assert.equal(
      await dialog
        .getByRole("button", { name: "Remove dbSNP common rsIDs · Build 38" }) // locator-guard: dynamic — fixture-derived name, path or reference build label
        .evaluate((element) => element === document.activeElement),
      true
    );
    await dialog.getByRole("button", { name: "Keep it" }).click();
    assert.equal(removed, false);
    await (await referenceAction(data, "Remove dbSNP common rsIDs · Build 38")).click();
    await dialog.getByRole("button", { name: "Remove dbSNP common rsIDs · Build 38" }).click(); // locator-guard: dynamic — composed reference name and build
    await data.locator('a[href="/next/jobs/remove-fixture"]').waitFor();
    assert.equal(removed, true);
    await page.getByRole("combobox", { name: "Status", exact: true }).selectOption("viewer");
    await data.getByRole("row", { name: /dbSNP common rsIDs · Build 38/ }).waitFor();
    assert.equal(await data.getByRole("row", { name: /VEP cache/ }).count(), 0);
    await assertMainFits(page);
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/reference-data.png`, fullPage: true });
  });

  test("ActionMenu labelled and icon-only reference triggers keep their layout", { timeout: 45_000 }, async (t) => {
    const page = await openPage(t, { colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
            genomes: [{ name: "custom.fa" }],
            annotations: {},
            vepCache: { versions: [] },
          },
          listing: { genomes: [] },
          removalAllowed: false,
        },
      })
    );
    await mkdir(output, { recursive: true });
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`${sharedUrl}/next/references/data`, { waitUntil: "domcontentloaded" });
      const view = page.getByRole("button", { name: "View", exact: true });
      await view.waitFor();
      const viewMetrics = await view.evaluate((element) => {
        const style = globalThis.getComputedStyle(element);
        const bounds = element.getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(element.firstChild);
        const lines = [...text.getClientRects()];
        const chevron = element.querySelector("svg").getBoundingClientRect();
        return {
          display: style.display,
          whiteSpace: style.whiteSpace,
          width: bounds.width,
          height: bounds.height,
          textLines: lines.length,
          textRight: lines[0].right,
          chevronLeft: chevron.left,
          textCenter: lines[0].top + lines[0].height / 2,
          chevronCenter: chevron.top + chevron.height / 2,
        };
      });
      assert.equal(viewMetrics.display, "inline-flex");
      assert.equal(viewMetrics.whiteSpace, "nowrap");
      assert.equal(viewMetrics.textLines, 1);
      assert.ok(viewMetrics.chevronLeft > viewMetrics.textRight, "Chevron follows the label on the same line");
      assert.ok(Math.abs(viewMetrics.textCenter - viewMetrics.chevronCenter) < 2);
      assert.ok(viewMetrics.width > 40, `View trigger must fit its label at ${width}px`);
      if (width === 1440) assert.ok(viewMetrics.height <= 34);
      else assert.equal(viewMetrics.height, 44, "Keep the mobile touch target");
      await page.locator(".heading").screenshot({ path: `${output}/action-menu-header-${width}-light.png` });

      await page.goto(`${sharedUrl}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      const actions = page.getByRole("button", { name: "Actions for custom.fa" });
      await actions.waitFor();
      const rowMetrics = await actions.evaluate((element) => {
        const bounds = element.getBoundingClientRect();
        return {
          display: globalThis.getComputedStyle(element).display,
          width: bounds.width,
          height: bounds.height,
          iconOnly: element.parentElement.classList.contains("icon-only"),
        };
      });
      assert.equal(rowMetrics.iconOnly, true);
      assert.equal(rowMetrics.display, "inline-flex");
      // components.css preserves a 44px minimum inline size for mobile ui-button touch targets.
      assert.equal(rowMetrics.width, width === 1440 ? 38 : 44);
      assert.equal(rowMetrics.height, width === 1440 ? 28 : 44);
      await actions.click();
      await assertMenuInViewport(page);
      await page.screenshot({ path: `${output}/action-menu-genome-row-${width}-light.png` });
      await page.keyboard.press("Escape");
    }
  });

  test("reference checks work on an unindexed FASTA and keep the chosen aligner", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
            genomes: [{ name: "custom.fa" }],
            annotations: {},
            vepCache: { versions: [] },
          },
          listing: { genomes: [] },
          removalAllowed: false,
        },
      })
    );
    const requests = [];
    await page.route("**/api/next/references/check", (route) => {
      const { action, aligner } = route.request().postDataJSON();
      requests.push([action, aligner]);
      return route.fulfill({ json: { job: { id: action } } });
    });
    await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
    assert.equal(await page.getByText("/fixtures/genomes", { exact: true }).isVisible(), false); // locator-guard: dynamic — fixture path
    await page.getByText("Show paths", { exact: true }).click();
    await page.getByText("/fixtures/genomes", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    assert.equal(await page.getByRole("menuitem", { name: "Verify custom.fa" }).count(), 0);
    await (await referenceAction(page, "Verify custom.fa")).click();
    const result = page.getByRole("link", { name: "View job result" });
    await result.waitFor();
    assert.equal(await result.getAttribute("href"), "/next/jobs/verify");
    const actions = page.getByRole("button", { name: "Actions for custom.fa" });
    await actions.focus();
    await page.keyboard.press("Enter");
    await assertMenuInViewport(page);
    const bwa = page.getByRole("menuitemradio", { name: "bwa", exact: true });
    await bwa.waitFor();
    assert.ok(
      ["start", "left"].includes(
        await page.locator(".menu-group-label").evaluate((el) => globalThis.getComputedStyle(el).textAlign)
      ),
      "Aligner group label must align with the menu items"
    );
    assert.equal(await bwa.evaluate((element) => element === document.activeElement), true);
    assert.equal(await bwa.getAttribute("aria-checked"), "true");
    assert.equal(await bwa.locator("svg").isVisible(), true);
    await page
      .getByRole("group", { name: "Aligner for custom.fa" })
      .getByText("Aligner for custom.fa", { exact: true })
      .waitFor();
    await page.keyboard.press("ArrowDown");
    const bwaMem2 = page.getByRole("menuitemradio", { name: "bwa-mem2", exact: true });
    assert.equal(await bwaMem2.evaluate((element) => element === document.activeElement), true);
    await page.keyboard.press("Enter");
    assert.equal(await bwaMem2.getAttribute("aria-checked"), "true");
    assert.equal(await bwa.getAttribute("aria-checked"), "false");
    assert.equal(await bwaMem2.locator("svg").isVisible(), true);
    assert.equal(await bwa.locator("svg").isVisible(), false);
    await page.keyboard.press("ArrowDown");
    const buildIndexes = page.getByRole("menuitem", { name: "Build indexes for custom.fa" });
    assert.equal(await buildIndexes.evaluate((element) => element === document.activeElement), true);
    const indexCheck = await waitForApiResponse(page, url, "/api/next/references/check", () =>
      page.keyboard.press("Enter")
    );
    assert.equal(indexCheck.ok(), true);
    assert.equal(indexCheck.request().postDataJSON().aligner, "bwa-mem2");
    await page.getByRole("menu").waitFor({ state: "hidden" });
    assert.equal(await actions.evaluate((element) => element === document.activeElement), true);
    await actions.press("Enter");
    await bwa.waitFor();
    assert.ok(
      ["start", "left"].includes(
        await page.locator(".menu-group-label").evaluate((el) => globalThis.getComputedStyle(el).textAlign)
      ),
      "Aligner group label must align with the menu items"
    );
    await page.keyboard.press("Tab");
    await page.getByRole("menu").waitFor({ state: "hidden" });
    const countCheck = await waitForApiResponse(page, url, "/api/next/references/check", async () =>
      (await referenceAction(page, "Count N bases in custom.fa")).click()
    );
    assert.equal(countCheck.ok(), true);
    await result.waitFor();
    assert.equal(await result.getAttribute("href"), "/next/jobs/count-ns");
    await page.setViewportSize({ width: 390, height: 844 });
    await referenceAction(page, "Verify custom.fa");
    await assertMenuInViewport(page);
    await page.keyboard.press("Escape");
    await page.getByRole("menu").waitFor({ state: "hidden" });
    const trigger = page.getByRole("button", { name: "Actions for custom.fa" });
    assert.equal(await trigger.evaluate((element) => element === document.activeElement), true);
    await assertMainFits(page);
    assert.deepEqual(requests, [
      ["verify", undefined],
      ["index", "bwa-mem2"],
      ["count-ns", undefined],
    ]);
  });

  test(
    "#1999: reference inventory keeps removal behind opt-in and confirmation, and recovers after a conflict",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1440, height: 900 }, colorScheme: "light" });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const library = "/fixtures/reference";
      const status = {
        referenceLibrary: { path: library, exists: true },
        referenceGenomeLibrary: { available: true },
        genomes: [{ name: "hs38.fa.gz", configured: true, faiIndex: true, gziIndex: true, dictionary: true }],
        annotations: {
          clinvar: { hg38: { file: "clinvar_hg38.vcf.gz", installed: false }, hg19: { installed: false } },
        },
        vepCache: { versions: [] },
      };
      const token = "1".repeat(64);
      const partial = {
        code: "GRCh37-",
        file: "fixture-primary.fa.gz",
        build: "GRCh37",
        status: "incomplete",
        size_bytes: 300_000_000,
        removal_token: token,
      };
      const missing = { code: "hs38d1", file: "hs38d1.fa.gz", build: "GRCh38", status: "missing", size_bytes: 0 };
      const listing = {
        genomes: [
          {
            code: "hs38",
            file: "hs38.fa.gz",
            build: "GRCh38",
            status: "installed",
            size_bytes: 3_100_000_000,
            removal_token: token,
          },
          partial,
          missing,
          { ...missing, source: "another mirror" },
        ],
      };
      let unavailable = true;
      let removalAllowed = false;
      let attempts = 0;
      await page.route("**/api/next/references", (route) => {
        if (unavailable) return route.fulfill({ status: 503 });
        return route.fulfill({ json: { status, listing, removalAllowed } });
      });
      await page.route("**/api/next/references/remove", (route) => {
        assert.deepEqual(route.request().postDataJSON(), {
          library,
          genome: "GRCh37-",
          expected: token,
          confirmed: true,
        });
        if (++attempts === 1) return route.fulfill({ status: 409 });
        partial.status = "missing";
        return route.fulfill({ json: { bytes_freed: partial.size_bytes } });
      });

      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.getByRole("link", { name: "Reference genomes" }).click();
      await page.getByRole("heading", { name: "Reference genomes" }).waitFor();
      await page.getByRole("alert").waitFor();
      unavailable = false;
      const refresh = page.getByRole("button", { name: "Refresh" });
      await refresh.click();
      await page.getByRole("table", { name: "Reference genomes" }).waitFor();
      await assertMainFits(page);
      const table = page.getByRole("table", { name: "Reference genomes" });
      const missingGenome = table.getByRole("row").filter({ hasText: "hs38d1" });
      assert.equal(await missingGenome.count(), 1);
      assert.equal((await missingGenome.locator("td.num").innerText()).trim(), "");
      const filename = missingGenome.getByText("hs38d1.fa.gz", { exact: true }); // locator-guard: dynamic — fixture filename
      assert.equal(await filename.isVisible(), false);
      await missingGenome.locator("summary", { hasText: /^Details$/ }).click();
      await filename.waitFor();
      const genome = table.getByRole("row", { name: /^hs38 / });
      assert.equal(await genome.getByText(/BGZF \(\.gzi\)/).isVisible(), false);
      await genome.getByText("Configured default", { exact: true }).waitFor();
      await genome.locator("details.row-details > summary").click();
      await genome.getByText(/BGZF \(\.gzi\)/).waitFor();
      assert.equal(await page.getByRole("menuitem", { name: /^Remove/, includeHidden: true }).count(), 0);

      removalAllowed = true;
      await refresh.click();
      const remove = await referenceAction(page, "Remove GRCh37 primary assembly"); // locator-guard: dynamic — reference action composed with its display name
      await remove.waitFor();
      await page.getByRole("rowheader", { name: "GRCh37 primary assembly", exact: true }).waitFor();
      assert.equal(
        await page.getByRole("menuitem", { name: "Remove hs38", exact: true, includeHidden: true }).count(),
        0
      );
      await mkdir(output, { recursive: true });
      await page.screenshot({ path: `${output}/references-light.png` });
      await page.emulateMedia({ colorScheme: "dark" });
      await page.screenshot({ path: `${output}/references-dark.png` });

      await remove.click();
      const confirm = page.getByRole("dialog", { name: "Remove GRCh37 primary assembly?" });
      const warning = await confirm.innerText();
      assert.match(warning, /This deletes the reference’s FASTA and its indexes, or the leftover partial download\./);
      assert.match(warning, /Genome files and completed results stay where they are/);
      assert.doesNotMatch(warning, /%\{/);
      await confirm.getByRole("button", { name: "Keep it" }).click();
      assert.equal(attempts, 0);
      await (await referenceAction(page, "Remove GRCh37 primary assembly")).click();
      await confirm.getByRole("button", { name: "Remove GRCh37 primary assembly" }).click(); // locator-guard: dynamic — reference action composed with its display name
      await page.getByText(/Couldn’t remove this reference/).waitFor();
      await (await referenceAction(page, "Remove GRCh37 primary assembly")).click();
      await confirm.getByRole("button", { name: "Remove GRCh37 primary assembly" }).click(); // locator-guard: dynamic — reference action composed with its display name
      await page.getByText("GRCh37 primary assembly removed.").waitFor(); // locator-guard: dynamic — fixture reference name
      await table.getByRole("row", { name: /GRCh37 primary assembly.*Not installed/ }).waitFor();

      // Check Reference data page shows annotations and Viewer data.
      await page.getByRole("link", { name: "Reference data" }).click();
      await page.getByRole("heading", { name: "Reference data" }).waitFor();
      const dataTable = page.getByRole("table", { name: "Reference data" });
      const clinvar = dataTable.getByRole("row", { name: /ClinVar/ });
      await clinvar.locator("details.row-details > summary").click();
      await clinvar.getByText("Build 38 · Needs indexes", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
      await clinvar.getByText("Build 37 · Not installed", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived reference label
      await page.locator("summary", { hasText: /^Viewer data$/ }).click();
      const viewerData = page.getByRole("region", { name: "Viewer data" });
      await viewerData.getByText("downloads/genes_hg38.tsv", { exact: true }).waitFor();
      await viewerData.getByText("wgsextract data get cytobands --build hg38", { exact: true }).waitFor();
      assert.doesNotMatch(await viewerData.innerText(), /\/fixtures\/reference|Not installed/);

      await page.getByRole("link", { name: "Reference genomes" }).click();
      await page.getByRole("heading", { name: "Reference genomes" }).waitFor();
      status.referenceLibrary.exists = false;
      status.genomes[0].gziIndex = false;
      removalAllowed = false;
      await page.getByRole("button", { name: "Refresh" }).click();
      await page.getByText(/annotation library is unavailable/).waitFor();
      assert.match(await table.getByRole("row", { name: /^hs38 / }).innerText(), /Needs indexes/);
    }
  );

  test(
    "#1993: reviewing a reference never starts a download until the user accepts",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const library = "/fixtures/reference";
      const row = { code: "GRCh38-", file: "tiny.fa.gz", build: "GRCh38", status: "missing", size_bytes: 0 };
      const ftp = { ...row, code: "ftp-ref", file: "ftp.fa.gz", url: "ftp://public.example/ftp.fa.gz" };
      const unsupported = { ...row, code: "sftp-ref", file: "sftp.fa.gz", url: "sftp://public.example/sftp.fa.gz" };
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: library, exists: true },
              referenceGenomeLibrary: { available: true },
              genomes: [],
              annotations: {},
              vepCache: { versions: [] },
            },
            listing: { genomes: [row, ftp, unsupported] },
            downloadsAvailable: true,
            removalAllowed: false,
          },
        })
      );
      let allowed = false;
      const approvals = [];
      await page.route("**/api/next/references/download", (route) => {
        const body = route.request().postDataJSON();
        assert.equal(body.id, "GRCh38-");
        if (body.approval) {
          approvals.push(body.approval);
          return route.fulfill({ json: { job: { id: "request-job" } } });
        }
        return route.fulfill({
          json: {
            consent: {
              mode: allowed ? "low" : "blocked",
              approval: allowed ? "new-ticket" : undefined,
              origins: ["https://public.example"],
              folders: [library],
              files: ["tiny.fa.gz"],
              downloadBytes: null,
            },
          },
        });
      });
      await page.goto(`${url}/next/references/genomes?genome=GRCh38-`, { waitUntil: "domcontentloaded" });
      const review = page.getByRole("button", { name: "Download… for GRCh38 primary assembly" }); // locator-guard: dynamic — reference action composed with its display name
      const dialog = page.getByRole("dialog", { name: "Download GRCh38 primary assembly?" });
      const allow = dialog.getByRole("button", { name: "Allow and download" });
      await page.getByText("This download source isn’t supported here.").waitFor();
      assert.equal(await page.getByRole("button", { name: /Download.*for ftp-ref/ }).count(), 1);
      assert.equal(await page.getByRole("button", { name: /Download.*for sftp-ref/ }).count(), 0);
      await review.click();
      await dialog.getByText("https://public.example", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
      await dialog.getByText(library, { exact: true }).waitFor();
      await dialog.getByText(/Unknown. No size request/).waitFor();
      assert.equal(await allow.count(), 0);
      await page.keyboard.press("Escape");
      allowed = true;
      await review.click();
      await dialog.getByRole("button", { name: "Cancel" }).click();
      assert.deepEqual(approvals, []);
      await review.click();
      await allow.click();
      await page.getByRole("link", { name: "Open Jobs", exact: true }).waitFor();
      assert.deepEqual(approvals, ["new-ticket"]);
    }
  );

  test(
    "#1993: known references offer scoped downloads, covered build-only gVCFs stay out of unmatched, and build-only CRAMs stay visible",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const library = "/fixtures/reference";
      const folders = [library, "/fixtures/genomes"];
      let state = "setup";
      const genome = (name, ref, build = "hg38") => ({
        id: name,
        name,
        kind: "BAM",
        build,
        ref,
        size_bytes: 50,
        status: "ready",
      });
      await page.route("**/v1/library*", (route) =>
        route.fulfill({
          json: {
            people: [
              { id: "r", name: "Reginald", files: [genome("first.bam", "hs38")] },
              { id: "h", name: "Helen", files: [genome("second.bam", "hs38")] },
              { id: "g", name: "Gordon", files: [genome("gordon.bam", "hs37d5")] },
              { id: "s", name: "Sam", files: [genome("single.bam", "hs38-single")] },
              {
                id: "a",
                name: "Alex",
                files: [
                  genome("Nebula BAM", "hs38d1"),
                  { ...genome("build-only.g.vcf.gz", undefined), kind: "gVCF" },
                  { ...genome("build-only.cram", undefined), kind: "CRAM" },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: library, exists: state === "ready" },
              referenceGenomeLibrary: { available: state === "ready" },
              genomes:
                state === "ready"
                  ? [
                      { name: "hs38.fa.gz", sizeBytes: 3_100_000_000, faiIndex: true, gziIndex: true },
                      { name: "hs38-single", sizeBytes: 900_000_000, faiIndex: true },
                    ]
                  : [],
              annotations: {},
              vepCache: { versions: [] },
            },
            listing: {
              genomes: [
                {
                  code: "hs38",
                  file: "hs38.fa.gz",
                  build: "hg38",
                  status: state === "ready" ? "installed" : "unknown",
                },
                {
                  code: "hs37d5",
                  file: "hs37d5.fa.gz",
                  build: "hg19",
                  status: state === "ready" ? "incomplete" : "unknown",
                },
                { code: "hs38d1", file: "hs38d1.fa.gz", build: "hg38", status: "missing", remote_bytes: 1_000_000_000 },
                { code: "hg19", file: "hg19.fa.gz", build: "hg19", status: "missing" },
              ],
            },
            downloadsAvailable: true,
            removalAllowed: false,
            folders: {
              state,
              canCreate: state === "setup",
              missing: state === "ready" ? [] : folders,
              disk: "fixture-mount",
            },
          },
        })
      );
      await page.route("**/api/next/references/folders/create", (route) => {
        assert.deepEqual(route.request().postDataJSON(), { confirmed: true, expected: folders });
        state = "ready";
        return route.fulfill({ json: { ok: true } });
      });
      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      const create = page.getByRole("button", { name: "Create reference folders" });
      await page.getByText("Reference folders aren’t set up yet.").waitFor();
      assert.equal(await page.getByText(/reconnect it/).count(), 0);
      await create.click();

      const table = page.getByRole("table", { name: "Reference genomes" });
      const groupedUse = table.getByText("Used by Reginald and Helen", { exact: true });
      await groupedUse.click();
      await table.getByText("first.bam · Reginald", { exact: true }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
      await table.getByText("Used by Sam · single.bam", { exact: true }).waitFor();
      await table.getByText("Needed by Alex · Nebula BAM").waitFor();
      // Non-CRAM build-only gVCF is covered by installed hs38 (GRCh38) and not falsely flagged,
      // while build-only CRAM stays visible with actionable links and zero guessed download buttons.
      assert.equal(await page.getByRole("listitem").filter({ hasText: "build-only.g.vcf.gz" }).count(), 0);
      const buildOnly = page.getByRole("listitem").filter({ hasText: "build-only.cram" });
      await buildOnly.getByText("Exact reference not verified").waitFor();
      assert.match(await buildOnly.innerText(), /Alex.*Build 38/s);
      assert.equal(await buildOnly.getByRole("button").count(), 0);
      await buildOnly.getByRole("link", { name: "Alex" }).waitFor(); // locator-guard: dynamic — fixture person name
      await buildOnly.getByRole("link", { name: "Identify reference" }).waitFor();
      await buildOnly.getByRole("link", { name: "Realign" }).waitFor();
      await table.getByText("Partial download", { exact: true }).waitFor();
      await table.getByRole("button", { name: "Resume… for hs37d5" }).waitFor();
      await table.getByRole("button", { name: "Download 1 GB for hs38d1" }).waitFor(); // locator-guard: dynamic — reference action composed with fixture download size
      const intro = page.getByText(/4 GB of reference genomes installed\./);
      await intro.waitFor();
      assert.doesNotMatch(await intro.innerText(), /fixture-mount/);
      const hg19Row = table.getByRole("row", { name: /^hg19 / });
      await hg19Row.locator("details.row-details > summary").click();
      await hg19Row.getByText(/early Dante/i).waitFor();
      assert.equal((await hg19Row.locator("td.num").innerText()).trim(), "");
      // Filter to needed genomes keeps only the rows used by library files.
      await page.getByRole("combobox", { name: "Show" }).selectOption("needed");
      assert.equal(await table.getByRole("row", { name: /^hg19 / }).count(), 0);
      await table.getByRole("row", { name: /^hs38d1 / }).waitFor();

      state = "unavailable";
      await page.getByRole("button", { name: "Refresh" }).click();
      await page.getByText(/reconnect it and refresh/).waitFor();
      assert.equal(await create.count(), 0);
    }
  );

  test(
    "#2060: resuming a reference from References links the interrupted attempt and locks Jobs during submission",
    {
      timeout: 45_000,
    },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const library = "/fixtures/reference";
      const parent = {
        id: "reference-interrupted",
        op: "ref/get",
        lane: "download",
        status: "interrupted",
        created: "2026-01-01",
        started: "2026-01-01",
        output_count: 0,
        reference_download: { code: "tiny", library },
        error: { message: "Original reference interruption" },
      };
      let jobs = [
        parent,
        {
          ...parent,
          id: "other-library",
          created: "2026-01-02",
          reference_download: { code: "tiny", library: "/fixtures/elsewhere" },
          error: { message: "Unrelated reference interruption" },
        },
        {
          ...parent,
          id: "queued-cancellation",
          created: "2026-01-03",
          status: "cancelled",
          started: undefined,
          error: undefined,
        },
      ];
      const row = { code: "tiny", file: "tiny.fa.gz", build: "GRCh38", status: "incomplete", size_bytes: 12 };
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: library, exists: true },
              referenceGenomeLibrary: { available: true },
              genomes: [],
              annotations: {},
              vepCache: { versions: [] },
            },
            listing: { genomes: [row] },
            downloadsAvailable: true,
            removalAllowed: false,
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
      const sent = Promise.withResolvers();
      const finish = Promise.withResolvers();
      let submissions = 0;
      let standalone = 0;
      await page.route("**/api/next/references/download", (route) => {
        standalone += 1;
        return route.fulfill({ status: 500 });
      });
      await page.route("**/v1/jobs/*/rerun", async (route) => {
        assert.match(route.request().url(), /\/reference-interrupted\/rerun$/);
        const body = route.request().postDataJSON();
        assert.equal(body.resume, true);
        if (!body.approval)
          return route.fulfill({
            status: 409,
            json: {
              consent: {
                mode: "low",
                approval: "resume-ticket",
                origins: ["https://public.example"],
                files: ["tiny.fa.gz"],
                folders: [library],
              },
            },
          });
        submissions += 1;
        assert.equal(body.approval, "resume-ticket");
        sent.resolve();
        await finish.promise;
        const child = {
          ...parent,
          id: "reference-resumed",
          status: "succeeded",
          rerun_of: parent.id,
          error: undefined,
        };
        jobs = [...jobs, child];
        row.status = "installed";
        await route.fulfill({ status: 202, json: child });
      });
      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      await page.getByRole("button", { name: "Resume… for tiny" }).click();
      const dialog = page.getByRole("dialog", { name: "Resume this public download?" });
      await dialog.getByText(library, { exact: true }).waitFor();
      assert.equal(submissions, 0);
      await dialog.getByRole("button", { name: "Allow and resume" }).click();
      await sent.promise;
      try {
        await page.evaluate(() => {
          globalThis.history.pushState(null, "", "/next/jobs");
          globalThis.dispatchEvent(new globalThis.PopStateEvent("popstate"));
        });
        const needs = page.getByRole("region", { name: "Needs you" });
        const original = needs.getByRole("article").filter({ hasText: "Original reference interruption" });
        await original.waitFor();
        await original.getByText("Sending rerun request…").waitFor();
        assert.equal(await original.getByRole("button", { name: "Resume download…" }).count(), 0);
        assert.equal(submissions, 1);
        assert.equal(standalone, 0);
        finish.resolve();
        await original.waitFor({ state: "hidden" });
        await page.getByRole("region", { name: "History" }).getByText("Original reference interruption").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
        await needs.getByText("Unrelated reference interruption").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
      } finally {
        finish.resolve();
      }
    }
  );

  test("#2907 E2: failed program checks keep one setup link and recover through the header", async (t) => {
    const page = await openPage(t, { viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const checks = [];
    await page.route("**/api/next/tools", (route) => {
      checks.push(route.request().postDataJSON());
      return route.fulfill({ json: checks.length === 1 ? { status: "check_failed" } : { status: "ok", tools: [] } });
    });
    await page.goto(`${sharedUrl}/next/programs`, { waitUntil: "domcontentloaded" });
    await page
      .getByRole("alert")
      .getByText("Couldn’t check installed programs. Open Setup to check the installation, then try again.", {
        exact: true,
      })
      .waitFor();
    // #2907 E2: setup remains beside the failure, not duplicated in the heading.
    const setup = page.getByRole("link", { name: "Open setup", exact: true });
    assert.equal(await setup.count(), 1);
    assert.equal(await setup.getAttribute("href"), "/next/setup");
    assert.equal(await page.locator(".heading").getByRole("link", { name: "Open setup", exact: true }).count(), 0);
    await page.getByRole("button", { name: "Check again", exact: true }).click();
    await page.getByRole("alert").waitFor({ state: "hidden" });
    assert.equal(await setup.count(), 1);
    assert.equal(await page.locator(".heading").getByRole("link", { name: "Open setup", exact: true }).count(), 1);
    assert.deepEqual(checks, [{ diagnostics: true }, { diagnostics: true, force: true }]);
  });

  test(
    "#2180: sidebar links, search and inline download cancel work across the three pages",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 840 } });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      const library = "/fixtures/reference";
      let cancelled = false;
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: library, exists: true },
              referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
              genomes: [{ name: "hs38.fa.gz", sizeBytes: 3_100_000_000, faiIndex: true, gziIndex: true }],
              annotations: { clinvar: { hg38: { installed: true } } },
              managedResources: { hg38: { "gene-map": "installed" }, hg19: { "gene-map": "installed" } },
              ancestry: { installed: false, file: "/fixtures/reference/ancestry.npz" },
              vepCache: { versions: [] },
            },
            listing: {
              genomes: [
                { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "installed", size_bytes: 3_100_000_000 },
                {
                  code: "T2Tv20",
                  file: "chm13v2.0.fa.gz",
                  build: "t2t",
                  status: "missing",
                  size_bytes: 0,
                  remote_bytes: 1_000_000_000,
                },
              ],
            },
            downloadsAvailable: true,
            removalAllowed: false,
            resourceRemovalAllowed: false,
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) =>
        route.fulfill({
          json: {
            jobs: cancelled
              ? []
              : [
                  {
                    id: "t2t-dl",
                    op: "ref/get",
                    lane: "download",
                    status: "running",
                    created: "2026-01-01T00:00:00Z",
                    reference_download: { code: "T2Tv20", library },
                    progress: { fraction: 0.4, bytes_done: 400_000_000, bytes_total: 1_000_000_000, eta_s: 30 },
                  },
                ],
          },
        })
      );
      await page.route("**/api/next/jobs/t2t-dl/events", (route) =>
        route.fulfill({ contentType: "text/event-stream", body: "" })
      );
      await page.route("**/api/next/jobs/t2t-dl", (route) => {
        assert.equal(route.request().method(), "DELETE");
        cancelled = true;
        return route.fulfill({ json: { status: "cancelled" } });
      });
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({
          json: {
            status: "ok",
            tools: [
              { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
              { name: "sniffles", group: "optional", status: "missing", environment: "pacbio", canInstall: true },
            ],
          },
        })
      );

      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      const nav = page.getByRole("navigation", { name: "WGS Extract" });
      await nav.getByRole("link", { name: "Reference genomes", exact: true }).waitFor();
      await nav.getByRole("link", { name: "Reference data", exact: true }).waitFor();
      await nav.getByRole("link", { name: "Installed programs", exact: true }).waitFor();
      assert.equal(
        await nav.getByRole("link", { name: "Reference genomes", exact: true }).getAttribute("aria-current"),
        "page"
      );
      assert.equal(
        await nav
          .getByRole("link", { name: "Reference genomes", exact: true })
          .locator('svg[data-wgse-icon="reference-genome"][aria-hidden="true"]')
          .count(),
        1
      );
      assert.equal(
        await page
          .getByRole("heading", { name: "Reference genomes", exact: true })
          .locator('svg[data-wgse-icon="reference-genome"][aria-hidden="true"]')
          .count(),
        1
      );
      assert.equal(
        await nav
          .getByRole("link", { name: "Report issue", exact: true })
          .locator('svg.lucide-bug[aria-hidden="true"]')
          .count(),
        1
      );
      assert.equal(await nav.locator("svg.lucide-server").count(), 0);

      const genomesTable = page.getByRole("table", { name: "Reference genomes" });
      const t2tRow = genomesTable.getByRole("row", { name: /T2T-CHM13 v2\.0/ });
      await t2tRow.getByRole("progressbar").waitFor();
      await t2tRow.getByText("400 MB of 1 GB transferred · About 30 sec left in this step").waitFor(); // locator-guard: dynamic — formatted fixture bytes and ETA
      assert.equal(await page.getByRole("progressbar").count(), 1);
      await t2tRow.getByRole("button", { name: "Stop job…" }).click();
      await page.getByRole("dialog", { name: "Stop this download?" }).getByRole("button", { name: "Stop job" }).click();
      await t2tRow.getByRole("button", { name: /Download 1 GB for T2T-CHM13/ }).waitFor();
      assert.equal(cancelled, true);

      await page.getByRole("searchbox", { name: "Filter reference genomes" }).fill("hs38");
      assert.equal(await genomesTable.getByRole("row", { name: /T2T-CHM13/ }).count(), 0);
      await genomesTable.getByRole("row", { name: /^hs38/ }).waitFor();

      await nav.getByRole("link", { name: "Reference data", exact: true }).click();
      await page.getByRole("heading", { name: "Reference data", exact: true }).waitFor();
      assert.equal(
        await nav
          .getByRole("link", { name: "Reference data", exact: true })
          .locator('svg.lucide-database[aria-hidden="true"]')
          .count(),
        1
      );
      assert.equal(
        await page
          .getByRole("heading", { name: "Reference data", exact: true })
          .locator('svg.lucide-database[aria-hidden="true"]')
          .count(),
        1
      );
      assert.equal(new URL(page.url()).pathname, "/next/references/data");
      assert.equal(
        await nav.getByRole("link", { name: "Reference data", exact: true }).getAttribute("aria-current"),
        "page"
      );
      assert.equal(
        await nav.getByRole("link", { name: "Reference genomes", exact: true }).getAttribute("aria-current"),
        null
      );
      const dataTable = page.getByRole("table", { name: "Reference data" });
      await dataTable.getByRole("row", { name: /Ancestral Roots reference/ }).waitFor();
      // #2907 E12: non-annotation resources retain their purposes without the blanket annotation-only caption.
      assert.equal(
        await page
          .getByText("Only annotation tools need these. Lineage, ancestry and microarray files don’t.", { exact: true })
          .count(),
        0
      );
      const geneMaps = dataTable
        .getByRole("row")
        .filter({ has: page.getByRole("rowheader", { name: "Gene maps", exact: true }) });
      await geneMaps.locator("summary").getByText("Details", { exact: true }).click();
      assert.equal(
        await geneMaps
          .getByText("RefSeq gene spans and exon models (GRCh37 & GRCh38) for gene filtering and the Genome Viewer.", {
            exact: true,
          })
          .count(),
        1
      );
      await page.getByRole("searchbox", { name: "Filter reference data" }).fill("ClinVar");
      await dataTable.getByRole("row", { name: /ClinVar/ }).waitFor();
      assert.equal(await dataTable.getByRole("row", { name: /Gene maps/ }).count(), 0);

      await nav.getByRole("link", { name: "Installed programs", exact: true }).click();
      await page.getByRole("heading", { name: "Installed programs", exact: true }).waitFor();
      assert.equal(new URL(page.url()).pathname, "/next/programs");
      assert.equal(
        await nav.getByRole("link", { name: "Installed programs", exact: true }).getAttribute("aria-current"),
        "page"
      );
      // #2907 E1: one page-level check, no row copies of the same whole-inventory action.
      const check = page.getByRole("button", { name: "Check again", exact: true });
      await check.waitFor();
      assert.equal(await check.count(), 1);
      assert.equal(await page.getByRole("button", { name: "Check again: samtools", exact: true }).count(), 0); // locator-guard: dynamic — composed program action
      assert.equal(
        await page
          .getByRole("table", { name: "Required and optional programs", exact: true })
          .getByRole("row")
          .filter({ has: page.getByRole("rowheader", { name: "samtools", exact: true }) })
          .getByRole("button")
          .count(),
        0
      );
      const recheck = await waitForApiResponse(page, url, "/api/next/tools", () => check.click());
      assert.deepEqual(recheck.request().postDataJSON(), { diagnostics: true, force: true });
      await assertMainFits(page);

      await page.setViewportSize({ width: 390, height: 844 });
      for (const [hash, title] of [
        ["references/genomes", "Reference genomes"],
        ["references/data", "Reference data"],
        ["programs", "Installed programs"],
      ]) {
        await page.goto(`${url}/next/${hash}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { name: title, exact: true }).waitFor();
        await page.locator(".inventory-table tbody tr").first().waitFor();
        await assertMainFits(page);
        const overflow = await page.evaluate(() => {
          const doc = document.documentElement.scrollWidth - globalThis.innerWidth;
          const scroller = document.querySelector(".table-scroll");
          const tableOverflow = scroller ? scroller.scrollWidth - scroller.clientWidth : 0;
          return { doc, tableOverflow };
        });
        assert.ok(overflow.doc <= 0, `${hash} page overflows horizontally by ${overflow.doc}px at 390px`);
        assert.ok(
          overflow.tableOverflow <= 0,
          `${hash} table overflows horizontally by ${overflow.tableOverflow}px at 390px`
        );
      }
    }
  );

  test(
    "#2194: annotation databases, ancestry and bootstrap support consent-gated install/update, metadata details, verification and confirmed removal",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 860 } });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const library = "/fixtures/ref";
      const status = {
        referenceLibrary: { path: library, exists: true },
        referenceGenomeLibrary: { available: true },
        genomes: [],
        annotations: {
          clinvar: {
            hg38: { installed: true, file: `${library}/downloads/clinvar_hg38.vcf.gz` },
            hg19: { installed: false },
          },
          gnomad: {
            hg38: { installed: true, file: `${library}/downloads/gnomad_hg38.vcf.bgz` },
            hg19: { installed: false },
          },
          cadd: {
            hg38: { installed: false },
            hg19: { installed: true, file: `${library}/downloads/cadd_hg19.tsv.gz` },
          },
          spliceai: { hg38: { installed: false }, hg19: { installed: false } },
          pharmgkb: { hg38: { installed: true, file: `${library}/downloads/pharmgkb_hg38.tsv.gz` } },
        },
        gnomadReleases: {
          "2.1.1": {
            hg38: { installed: true, file: `${library}/downloads/gnomad_hg38.vcf.bgz` },
            hg19: { installed: false, file: "" },
          },
          4.1: { hg38: { installed: false, file: "" } },
        },
        resourceSizes: { clinvar: 205_000_000, cadd: 86_000_000_000, ancestry: 16_200_000 },
        bootstrap: {
          installed: true,
          installedVersion: "0.3.0",
          availableVersion: "0.4.0",
          updateAvailable: true,
          downloadBytes: 193_219_540,
        },
        ancestry: { installed: true, file: `${library}/ancestry/wgsextract-ancestry-hgdp1kg-v1.npz` },
        vepCache: { versions: [] },
      };

      const downloadCalls = [];
      const resourceCalls = [];
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status,
            listing: { genomes: [] },
            removalAllowed: false,
            resourceRemovalAllowed: true,
            downloadsAvailable: true,
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/api/next/references/download", (route) => {
        const payload = route.request().postDataJSON();
        downloadCalls.push(payload);
        if (payload.approval) {
          if (payload.id === "bootstrap") {
            status.bootstrap.installedVersion = "0.4.0";
            status.bootstrap.updateAvailable = false;
          }
          return route.fulfill({ json: { job: { id: `dl-${payload.id}` } } });
        }
        return route.fulfill({
          json: {
            consent: {
              mode: "low",
              approval: `approve-${payload.id}`,
              origins: ["https://fixtures.invalid"],
              files: [`${payload.id}.dat`],
              folders: [`${library}/downloads`],
              downloadBytes: payload.id === "gnomad" ? 900_000_000_000 : 193_219_540,
            },
          },
        });
      });
      await page.route("**/api/next/references/resource", (route) => {
        const payload = route.request().postDataJSON();
        resourceCalls.push(payload);
        if (payload.action === "verify") return route.fulfill({ json: { job: { id: `verify-${payload.resource}` } } });
        assert.equal(payload.confirmed, true);
        if (payload.resource === "ancestry") status.ancestry.installed = false;
        if (payload.resource === "cadd" && payload.options?.build === "hg19")
          status.annotations.cadd.hg19 = { installed: false };
        return route.fulfill({ json: { job: { id: `rm-${payload.resource}` } } });
      });

      await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
      const table = page.getByRole("table", { name: "Reference data" });

      // Zero download calls happen on page load.
      await table.getByRole("row", { name: /ClinVar/ }).waitFor();
      assert.equal(downloadCalls.length, 0);

      // Details disclosure shows version, source, license and sizes offline.
      const clinvarRow = table.getByRole("row", { name: /ClinVar/ });
      await clinvarRow.locator("summary", { hasText: /^Details$/ }).click();
      assert.match(await clinvarRow.innerText(), /NCBI ClinVar|Public domain/);

      // Starter reference files direct update goes through consent disclosure before starting.
      const bootstrapRow = table.getByRole("row", { name: /Starter reference files/ });
      await bootstrapRow.getByRole("button", { name: "Update Starter reference files…" }).click();
      const bootstrapDialog = page.getByRole("dialog", { name: "Download Starter reference files?" });
      await bootstrapDialog.getByText("https://fixtures.invalid", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
      assert.equal(downloadCalls.length, 1);
      assert.equal(downloadCalls[0].id, "bootstrap");
      assert.equal(downloadCalls[0].approval, undefined);
      const bootstrapDownload = await waitForApiResponse(page, url, "/api/next/references/download", () =>
        bootstrapDialog.getByRole("button", { name: "Allow and download" }).click()
      );
      assert.equal(bootstrapDownload.ok(), true);
      await bootstrapDialog.waitFor({ state: "hidden" });
      assert.equal(downloadCalls.length, 2);
      assert.equal(downloadCalls[1].approval, "approve-bootstrap");

      // gnomAD release selector forwards the selected release for Verify, install/update and Remove.
      const gnomadRow = table.getByRole("row", { name: /gnomAD allele frequencies/ });
      const gnomadSelect = gnomadRow.getByRole("combobox", { name: "Release for gnomAD allele frequencies" });
      await (await referenceAction(gnomadRow, "Remove gnomAD allele frequencies · v2.1.1")).waitFor(); // locator-guard: dynamic — composed reference name and release
      await (await referenceAction(gnomadRow, "Verify gnomAD allele frequencies · v2.1.1 · Build 38")).click(); // locator-guard: dynamic — composed reference name, release, and build
      await gnomadRow.locator('a[href="/next/jobs/verify-gnomad"]').waitFor();
      assert.deepEqual(resourceCalls.at(-1), {
        resource: "gnomad",
        expected: library,
        options: { build: "hg38", release: "2.1.1" },
        action: "verify",
      });
      // #2247: with only v2.1.1 installed, v4.1 offers Install, not Verify, Remove or Update.
      await gnomadSelect.selectOption("4.1");
      const gnomadDetails = gnomadRow.locator("details.row-details");
      await gnomadDetails.locator("summary").click();
      await gnomadDetails.getByText("Build 38 · Not installed", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived name, path or reference build label
      assert.equal(await gnomadDetails.getByText("Build 37 · Not installed", { exact: true }).count(), 0); // locator-guard: dynamic — fixture-derived name, path or reference build label
      await gnomadDetails.locator("summary").click();
      await gnomadRow.getByRole("button", { name: "Install gnomAD allele frequencies · v4.1…" }).click(); // locator-guard: dynamic — composed reference name and release
      const gnomadDialog = page.getByRole("dialog", { name: "Download gnomAD allele frequencies · v4.1?" }); // locator-guard: dynamic — composed reference name and release
      assert.match(await gnomadDialog.innerText(), /900 GB/);
      assert.deepEqual(downloadCalls.at(-1), { kind: "resource", id: "gnomad", options: { release: "4.1" } });
      await gnomadDialog.getByRole("button", { name: "Cancel" }).click();
      await gnomadDialog.waitFor({ state: "hidden" });
      assert.deepEqual(
        await gnomadRow
          .getByRole("button", { name: /v4\.1/, includeHidden: true })
          .or(gnomadRow.getByRole("menuitem", { name: /v4\.1/, includeHidden: true }))
          .evaluateAll((buttons) => buttons.map((button) => button.getAttribute("aria-label") ?? button.textContent)),
        ["Install gnomAD allele frequencies · v4.1…"]
      );
      await gnomadSelect.selectOption("2.1.1");
      await gnomadRow.getByRole("button", { name: "Update gnomAD allele frequencies · v2.1.1…" }).waitFor(); // locator-guard: dynamic — composed reference name and release
      await (await referenceAction(gnomadRow, "Remove gnomAD allele frequencies · v2.1.1")).click(); // locator-guard: dynamic — composed reference name and release
      const gnomadConfirm = page.getByRole("dialog", { name: "Remove gnomAD allele frequencies · v2.1.1?" }); // locator-guard: dynamic — composed reference name and release
      const gnomadRemove = await waitForApiResponse(
        page,
        url,
        "/api/next/references/resource",
        () => gnomadConfirm.getByRole("button", { name: "Remove gnomAD allele frequencies · v2.1.1" }).click() // locator-guard: dynamic — composed reference name and release
      );
      assert.equal(gnomadRemove.ok(), true);
      await gnomadConfirm.waitFor({ state: "hidden" });
      assert.deepEqual(resourceCalls.at(-1), {
        resource: "gnomad",
        expected: library,
        options: { release: "2.1.1" },
        action: "remove",
        confirmed: true,
      });

      // CADD build selector switches between GRCh38 (missing -> Install) and GRCh37 (installed -> Verify/Remove).
      const caddRow = table.getByRole("row", { name: /CADD/ });
      const caddSelect = caddRow.getByRole("combobox", { name: "Build for CADD" });
      assert.equal(await caddRow.getByRole("button", { name: "Install CADD · Build 38…" }).count(), 1); // locator-guard: dynamic — composed reference name and build
      assert.equal(
        await caddRow
          .getByRole("menuitem", { name: "Remove CADD · Build 38", exact: true, includeHidden: true }) // locator-guard: dynamic — fixture-derived name, path or reference build label
          .count(),
        0
      );
      await caddSelect.selectOption("hg19");
      await (await referenceAction(caddRow, "Verify CADD · Build 37")).click(); // locator-guard: dynamic — composed reference name and build
      await caddRow.locator('a[href="/next/jobs/verify-cadd"]').waitFor();
      await (await referenceAction(caddRow, "Remove CADD · Build 37")).click(); // locator-guard: dynamic — composed reference name and build
      const caddConfirm = page.getByRole("dialog", { name: "Remove CADD · Build 37?" }); // locator-guard: dynamic — composed reference name and build
      const caddRemove = await waitForApiResponse(
        page,
        url,
        "/api/next/references/resource",
        () => caddConfirm.getByRole("button", { name: "Remove CADD · Build 37" }).click() // locator-guard: dynamic — composed reference name and build
      );
      assert.equal(caddRemove.ok(), true);
      await caddConfirm.waitFor({ state: "hidden" });
      assert.deepEqual(resourceCalls.at(-1), {
        resource: "cadd",
        expected: library,
        options: { build: "hg19" },
        action: "remove",
        confirmed: true,
      });

      // Ancestral Roots supports verify and confirmed removal when installed.
      const ancestryRow = table.getByRole("row", { name: /Ancestral Roots reference/ });
      await (await referenceAction(ancestryRow, "Verify Ancestral Roots reference")).click(); // locator-guard: dynamic — reference action composed with its display name
      await (await referenceAction(ancestryRow, "Remove Ancestral Roots reference")).click(); // locator-guard: dynamic — reference action composed with its display name
      const ancestryConfirm = page.getByRole("dialog", { name: "Remove Ancestral Roots reference?" });
      const ancestryRemove = await waitForApiResponse(
        page,
        url,
        "/api/next/references/resource",
        () => ancestryConfirm.getByRole("button", { name: "Remove Ancestral Roots reference" }).click() // locator-guard: dynamic — reference action composed with its display name
      );
      assert.equal(ancestryRemove.ok(), true);
      await ancestryConfirm.waitFor({ state: "hidden" });
      assert.deepEqual(resourceCalls.at(-1), {
        resource: "ancestry",
        expected: library,
        action: "remove",
        confirmed: true,
      });

      await assertMainFits(page);
    }
  );

  test(
    "#2683: Reference pages keep zero vertical shift during Refresh, avoid mid-token column wraps, and show accurate bootstrap & missing genome sizes",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1600, height: 920 } });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });

      const refRequests = [];
      let holdRefresh = null;
      const payload = {
        status: {
          referenceLibrary: { path: "/fixtures/ref", exists: true },
          referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
          genomes: [{ name: "hs38DH.fa.gz", sizeBytes: 3_200_000_000, faiIndex: true, gziIndex: true }],
          annotations: {
            gnomad: {
              hg38: { installed: true, file: "/fixtures/ref/downloads/gnomad_hg38.vcf.bgz" },
              hg19: { installed: false },
            },
            clinvar: {
              hg38: { installed: true, file: "/fixtures/ref/downloads/clinvar_hg38.vcf.gz" },
              hg19: { installed: true, file: "/fixtures/ref/downloads/clinvar_hg19.vcf.gz" },
            },
          },
          gnomadReleases: {
            "2.1.1": {
              hg38: { installed: true, file: "/fixtures/ref/downloads/gnomad_hg38.vcf.bgz" },
              hg19: { installed: false },
            },
            4.1: { hg38: { installed: false } },
          },
          bootstrap: {
            installed: true,
            availableVersion: "2",
            updateAvailable: false,
          },
          vepCache: { versions: [] },
        },
        listing: {
          genomes: [
            { code: "hs38DH", file: "hs38DH.fa.gz", build: "hg38", status: "installed", size_bytes: 3_200_000_000 },
            {
              code: "hg38",
              file: "hg38.fa.gz",
              build: "hg38",
              status: "missing",
              size_bytes: 42_180,
              remote_bytes: 983_000_000,
            },
            {
              code: "hg19",
              file: "hg19.fa.gz",
              build: "hg19",
              status: "missing",
              size_bytes: 42_180,
              remote_bytes: null,
            },
          ],
        },
        removalAllowed: true,
        resourceRemovalAllowed: true,
        downloadsAvailable: true,
      };

      await page.route("**/api/next/jobs?*", (route) =>
        route.fulfill({
          json: {
            jobs: [{ id: "old-ref-job", op: "data/get", status: "succeeded", created: "2026-01-01T00:00:00Z" }],
          },
        })
      );
      await page.route("**/api/next/references", async (route) => {
        refRequests.push(route.request().postDataJSON());
        if (holdRefresh) await holdRefresh.promise;
        return route.fulfill({ json: payload });
      });

      await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
      const dataTable = page.getByRole("table", { name: "Reference data" });
      await dataTable.waitFor();

      // 1. Wide desktop container expands beyond the 1080px standard cap at 1600px viewport.
      const pageWidth = await page.locator(".page").evaluate((el) => el.getBoundingClientRect().width);
      assert.ok(pageWidth > 1150, `Expected widened inventory container > 1150px at 1600px viewport, got ${pageWidth}`);

      // 2. Starter reference files reports Installed when status.bootstrap.installed === true (even without installedVersion).
      const bootstrapRow = dataTable.getByRole("row", { name: /Starter reference files/ });
      await bootstrapRow.locator("td.state-col").getByText("Installed", { exact: true }).waitFor();
      assert.equal(await bootstrapRow.getByText("Not installed", { exact: true }).count(), 0);
      assert.equal(await bootstrapRow.getByRole("button", { name: /Install Starter reference files/ }).count(), 0);
      await (await referenceAction(bootstrapRow, "Verify Starter reference files")).waitFor(); // locator-guard: dynamic — interpolated aria-label for Starter reference files

      // 3. Build pills and gnomAD multi-build statuses stay crisp without mid-token wrapping.
      const gnomadRow = dataTable.getByRole("row", { name: /gnomAD allele frequencies/ });
      assert.equal(await gnomadRow.locator(".build-label").innerText(), "Build 37 · Build 38");
      await gnomadRow.getByText("Some installed", { exact: true }).waitFor();
      assert.equal(await gnomadRow.locator("td.state-col .status").count(), 1);
      await gnomadRow.locator("details.row-details > summary").click();
      await gnomadRow.getByText("Build 37 · Not installed", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived name, path or reference build label
      await gnomadRow.getByText("Build 38 · Installed", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived name, path or reference build label

      // 4. Zero redundant unprompted re-poll on initial historical job-store hydration.
      assert.equal(refRequests.length, 1, `Expected 1 initial reference read, got ${refRequests.length}`);
      assert.deepEqual(refRequests[0], {});

      // 5. Clicking Refresh sends { force: true }, keeps the table rendered, and produces 0px vertical layout shift!
      const beforeY = await dataTable.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      holdRefresh = Promise.withResolvers();
      await page.getByRole("button", { name: "Refresh" }).click();
      await page.locator(".refresh-status").getByText("Checking reference library…").waitFor();
      const duringY = await dataTable.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      assert.equal(duringY, beforeY, `Table shifted vertically during Refresh: before=${beforeY}, during=${duringY}`);
      holdRefresh.resolve();
      holdRefresh = null;
      await page.getByRole("button", { name: "Refresh" }).evaluate((el) => !el.hasAttribute("disabled"));
      const afterY = await dataTable.evaluate((el) => Math.round(el.getBoundingClientRect().y));
      assert.equal(afterY, beforeY, `Table shifted vertically after Refresh: before=${beforeY}, after=${afterY}`);
      assert.deepEqual(refRequests.at(-1), { force: true });

      // 6. Switching to Reference genomes renders cached data immediately (stale-while-revalidate) and fixes missing hg38 size.
      await page
        .getByRole("navigation", { name: "WGS Extract" })
        .getByRole("link", { name: "Reference genomes" })
        .click();
      const genomesTable = page.getByRole("table", { name: "Reference genomes" });
      await genomesTable.waitFor();
      const hg38Row = genomesTable.getByRole("row", { name: /hg38/ });
      const hg38Text = await hg38Row.innerText();
      assert.doesNotMatch(hg38Text, /42,180 bytes/);
      assert.match(hg38Text, /983 MB/);
      const hg19Row = genomesTable.getByRole("row", { name: /hg19/ });
      const hg19Text = await hg19Row.innerText();
      assert.doesNotMatch(hg19Text, /42,180 bytes/);
      assert.equal((await hg19Row.locator("td.num").innerText()).trim(), "");

      await assertMainFits(page);
    }
  );

  test(
    "#2739: References folder strip, compact genome rows, full-width footnotes, and actionable unmatched rows work on desktop, mobile, and remote",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1920, height: 1080 } });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      let isRemote = false;
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            ui: "next",
            appVersion: "1.0.0",
            setupRevision: 1,
            workspace: "/fixtures/workspace",
            bundleWorkspace: "/fixtures/app",
            path: "/fixtures/config.toml",
            target: "/fixtures/config.toml",
            remote: isRemote,
            network: { mode: "manual", consent: "approved", allowUpdateChecks: false },
            values: {},
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
      await page.route(/\/(?:v1|api\/next)\/library(?:\?|$)/, (route) =>
        route.fulfill({
          json: {
            version: "1",
            people: [
              {
                id: "p".repeat(32),
                name: "Ada Lovelace",
                files: [
                  {
                    id: "1".repeat(64),
                    name: "ada-alias.bam",
                    kind: "BAM",
                    build: "GRCh38",
                    ref: "GRCh38",
                    size_bytes: 1_000_000,
                    status: "ready",
                  },
                  {
                    id: "2".repeat(64),
                    name: "ada-covered.g.vcf.gz",
                    kind: "gVCF",
                    build: "hg38",
                    size_bytes: 500_000,
                    status: "ready",
                  },
                  {
                    id: "3".repeat(64),
                    name: "ada-needs-id.cram",
                    kind: "CRAM",
                    build: "hg38",
                    ref: "/private/custom.fa",
                    size_bytes: 2_000_000,
                    status: "ready",
                  },
                  {
                    id: "4".repeat(64),
                    name: "ada-custom.bam",
                    kind: "BAM",
                    build: "hg38",
                    ref: "/private/custom.fa",
                    size_bytes: 1_500_000,
                    status: "ready",
                  },
                  {
                    id: "5".repeat(64),
                    name: "ada-t2t.vcf.gz",
                    kind: "VCF",
                    build: "t2t",
                    size_bytes: 300_000,
                    status: "ready",
                  },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: "/fixtures/long/path/reference-data", exists: true },
              referenceGenomeLibrary: { path: "/fixtures/long/path/reference-genomes", available: true },
              genomes: [{ name: "hs38.fa.gz", sizeBytes: 3_100_000_000, faiIndex: true, gziIndex: true }],
              annotations: { clinvar: { hg38: { installed: true }, hg19: { installed: false } } },
              managedResources: { hg38: { "gene-map": "installed" }, hg19: { "gene-map": "missing" } },
              bootstrap: { installed: true, installedVersion: "2.0", availableVersion: "2.0", updateAvailable: false },
              vepCache: { versions: [] },
            },
            listing: {
              genomes: [
                { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "installed", size_bytes: 3_100_000_000 },
                {
                  code: "GRCh37-",
                  file: "GRCh37.primary_assembly.genome.fa.gz",
                  build: "hg19",
                  tag: "EBI37h",
                  source: "GitHub",
                  sn_count: 84,
                  y_par_masked: true,
                  description: "GRCh37- (EBI Gencode Base Build 37 Model; @EU EBI) (primary)",
                  status: "missing",
                  size_bytes: 0,
                  remote_bytes: 890_000_000,
                },
              ],
            },
            removalAllowed: false,
            resourceRemovalAllowed: false,
            downloadsAvailable: true,
            ...(isRemote
              ? {
                  folders: {
                    state: "setup",
                    canCreate: true,
                    missing: ["/private/refs"],
                  },
                }
              : {}),
          },
        })
      );

      // 1. Reference genomes at 1920px: clean folder strip, compact rows, full-width footnotes, actionable unmatched row.
      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      const genomesTable = page.getByRole("table", { name: "Reference genomes" });
      await genomesTable.waitFor();

      const settingsLink = page
        .locator(".folder-strip")
        .getByRole("link", { name: "Change library folders in Settings" });
      await settingsLink.waitFor();
      assert.equal(await settingsLink.getAttribute("href"), "/next/settings");
      assert.equal(await page.getByText("/fixtures/long/path/reference-genomes").isVisible(), false); // locator-guard: dynamic — fixture folder path
      await page.locator(".folder-strip").getByText("Show paths", { exact: true }).click();
      await page.getByText("/fixtures/long/path/reference-genomes", { exact: true }).waitFor(); // locator-guard: dynamic — fixture folder path

      // Compact row title cell: raw catalog description hidden at rest, revealed inside Details.
      const grch37Row = genomesTable.getByRole("row", { name: /GRCh37 primary assembly/ });
      assert.equal(
        await grch37Row.getByText(/EBI Gencode Base Build 37 Model/).isVisible(),
        false,
        "Cryptic raw catalog description must stay inside Details at rest"
      );
      assert.equal(await grch37Row.locator(".row-name").innerText(), "Build 37");
      assert.match(await grch37Row.locator(".row-model").innerText(), /GRCh37 primary assembly.*Y PAR masked/);
      const grch37RowHeight = await grch37Row.evaluate((tr) => Math.round(tr.getBoundingClientRect().height));
      assert.ok(grch37RowHeight <= 76, `Expected compact genome row height <= 76px at rest, got ${grch37RowHeight}px`);
      await grch37Row.locator("details.row-details > summary").click();
      await grch37Row.getByText(/EBI Gencode Base Build 37 Model/).waitFor();
      await grch37Row.getByText("GRCh37.primary_assembly.genome.fa.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture genome filename

      // Full-width table footnotes (no narrow 76ch chop).
      const footnoteMetrics = await page.locator(".table-footnotes").evaluate((el) => {
        const style = globalThis.getComputedStyle(el);
        const innerWidth =
          el.getBoundingClientRect().width -
          (Number.parseFloat(style.paddingLeft) || 0) -
          (Number.parseFloat(style.paddingRight) || 0);
        const ps = [...el.querySelectorAll("p.utility-caption")].map((p) => ({
          width: Math.round(p.getBoundingClientRect().width),
          maxWidth: globalThis.getComputedStyle(p).maxWidth,
        }));
        return { innerWidth: Math.round(innerWidth), ps };
      });
      assert.ok(
        footnoteMetrics.innerWidth > 1100,
        `Expected wide footnotes container > 1100px, got ${footnoteMetrics.innerWidth}`
      );
      for (const para of footnoteMetrics.ps) {
        assert.equal(para.maxWidth, "none");
        assert.ok(
          Math.abs(footnoteMetrics.innerWidth - para.width) <= 20,
          `Expected footnote paragraph (${para.width}px) to match footnotes inner width (${footnoteMetrics.innerWidth}px)`
        );
      }

      // Actionable unmatched rows: covered BAM/gVCF excluded; CRAM, custom BAM, and uninstalled-build VCF get separate per-file rows.
      const unmatchedPanel = page.locator(".unmatched-panel");
      await unmatchedPanel.waitFor();
      assert.equal(await unmatchedPanel.getByText("ada-alias.bam").count(), 0); // locator-guard: dynamic — fixture filename
      assert.equal(await unmatchedPanel.getByText("ada-covered.g.vcf.gz").count(), 0); // locator-guard: dynamic — fixture filename

      const cramRow = unmatchedPanel.getByRole("listitem").filter({ hasText: "ada-needs-id.cram" });
      await cramRow.waitFor();
      assert.match(await cramRow.innerText(), /CRAM files require the exact reference sequence/);
      const cramPersonLink = cramRow.getByRole("link", { name: "Ada Lovelace" }); // locator-guard: dynamic — fixture person name
      assert.match((await cramPersonLink.getAttribute("href")) ?? "", /^\/next\/people\//);
      const cramIdentify = cramRow.getByRole("link", { name: "Identify reference" });
      assert.match((await cramIdentify.getAttribute("href")) ?? "", /ada-needs-id-cram.*op=inspect%2Fbuild/);
      const cramRealign = cramRow.getByRole("link", { name: "Realign" });
      assert.match(
        (await cramRealign.getAttribute("href")) ?? "",
        /^\/next\/task\/align\/.*ada-needs-id-cram.*tool=realign/
      );

      const bamRow = unmatchedPanel.getByRole("listitem").filter({ hasText: "ada-custom.bam" });
      await bamRow.waitFor();
      assert.match(
        (await bamRow.getByRole("link", { name: "Identify reference" }).getAttribute("href")) ?? "",
        /ada-custom-bam.*op=inspect%2Fbuild/
      );

      const vcfRow = unmatchedPanel.getByRole("listitem").filter({ hasText: "ada-t2t.vcf.gz" });
      await vcfRow.waitFor();
      assert.doesNotMatch(
        await vcfRow.innerText(),
        /realign/i,
        "Variant-only unmatched rows must not suggest realigning a VCF"
      );
      assert.equal(await vcfRow.getByRole("link", { name: "Realign" }).count(), 0);
      assert.match(
        (await vcfRow.getByRole("link", { name: "Inspect file" }).getAttribute("href")) ?? "",
        /ada-t2t-vcf-gz.*op=inspect/
      );
      await assertMainFits(page);

      // 2. Reference data page also hides raw paths at rest and spans full-width footnotes.
      await page.goto(`${url}/next/references/data`, { waitUntil: "domcontentloaded" });
      await page.getByRole("table", { name: "Reference data" }).waitFor();
      assert.equal(await page.getByText("/fixtures/long/path/reference-data").isVisible(), false); // locator-guard: dynamic — fixture folder path
      assert.equal(await page.locator(".folder-strip").count(), 0);
      assert.equal(await page.getByRole("button", { name: "Reset order", exact: true }).count(), 0);
      await page.getByRole("button", { name: "View", exact: true }).click();
      await page.getByRole("menuitem", { name: "Change library folders in Settings" }).waitFor();
      await page.getByRole("menuitem", { name: "Show paths" }).click();
      await page.getByText("/fixtures/long/path/reference-data", { exact: true }).waitFor(); // locator-guard: dynamic — fixture-derived name, path or reference build label
      await page.locator("summary", { hasText: /^Viewer data$/ }).click();
      const dataFootnoteWidth = await page
        .locator(".table-footnotes .viewer-data p")
        .first()
        .evaluate((p) => ({
          width: Math.round(p.getBoundingClientRect().width),
          maxWidth: globalThis.getComputedStyle(p).maxWidth,
        }));
      assert.equal(dataFootnoteWidth.maxWidth, "none");
      assert.ok(dataFootnoteWidth.width > 1100);
      await assertMainFits(page);

      // 3. Mobile 390px viewport fits cleanly.
      await page.setViewportSize({ width: 390, height: 844 });
      await assertMainFits(page);

      // 4. Remote mode hides folder strip, tool-launch links, and raw server paths from missing folders & reported references.
      isRemote = true;
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      await page.getByRole("table", { name: "Reference genomes" }).waitFor();
      assert.equal(await page.locator(".folder-strip").count(), 0, "Remote mode must not show local folder strip");
      assert.equal(
        await page.getByRole("button", { name: "Create reference folders" }).count(),
        0,
        "Remote mode must hide Create reference folders even when canCreate is true"
      );
      assert.equal(
        await page.locator(".unmatched-panel").getByRole("link", { name: "Identify reference" }).count(),
        0,
        "Remote mode must hide write/tool launch links on unmatched rows"
      );
      await page.locator(".unmatched-panel").getByRole("link", { name: "Ada Lovelace" }).first().waitFor(); // locator-guard: dynamic — fixture person name
      const remoteInnerText = await page.locator("main").innerText();
      const remoteTextContent = (await page.locator("main").textContent()) ?? "";
      for (const text of [remoteInnerText, remoteTextContent]) {
        assert.doesNotMatch(text, /\/private\/refs/, "Remote mode must never leak missing folder paths");
        assert.doesNotMatch(text, /\/private\/custom\.fa/, "Remote mode must never leak raw reported reference paths");
      }
      await assertMainFits(page);
    }
  );
});
