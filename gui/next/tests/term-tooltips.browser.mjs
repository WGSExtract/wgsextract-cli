import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function withPage(browser, options, fn) {
  const page = await browser.newPage(options);
  try {
    return await fn(page);
  } finally {
    await page.close();
  }
}

test(
  "#2736: converted term-definition tooltips support hover, click/tap toggle, Escape/outside-click dismissal, and viewport clamping",
  { timeout: 60_000 },
  async (t) => {
    const [url, browser] = await Promise.all([startPreview(t), launchBrowser(t)]);

    // Flow A: Desktop fine-pointer hover, click pin/toggle, outside click, and keyboard Escape/Enter.
    await withPage(browser, { viewport: { width: 1280, height: 800 }, colorScheme: "light" }, async (page) => {
      await page.goto(`${url}/next/task/haplogroups`);
      const lineage = page.getByRole("region", { name: "Lineage", exact: true });
      await lineage.waitFor();
      assert.equal(await lineage.locator("details.guided-more").count(), 0);

      const trigger = lineage.getByRole("button", { name: "Haplogroup", exact: true });
      const tooltipId = await trigger.getAttribute("aria-describedby");
      assert.ok(tooltipId, "Trigger exposes aria-describedby");
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");

      const tooltip = lineage.getByRole("tooltip");
      await tooltip.waitFor({ state: "hidden" });

      // Desktop hover opens tooltip and pointer leave closes it.
      await trigger.hover();
      await tooltip.waitFor();
      assert.equal(await tooltip.getAttribute("id"), tooltipId);
      assert.equal(await trigger.getAttribute("aria-expanded"), "true");
      assert.match(await tooltip.innerText(), /A haplogroup is a branch of the human lineage tree/);
      await page.mouse.move(10, 10);
      await tooltip.waitFor({ state: "hidden" });
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");

      // Click pins it open even after moving the pointer away, and outside click closes it.
      await trigger.click();
      await tooltip.waitFor();
      assert.equal(await trigger.getAttribute("aria-expanded"), "true");
      await page.mouse.move(10, 10);
      assert.equal(await tooltip.isVisible(), true);
      await page.mouse.click(10, 10);
      await tooltip.waitFor({ state: "hidden" });
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");

      // Second click on the trigger toggles it closed.
      await trigger.click();
      await tooltip.waitFor();
      await trigger.click();
      await tooltip.waitFor({ state: "hidden" });

      // Keyboard focus opens, Escape dismisses while keeping focus, Enter re-opens.
      await page.mouse.click(10, 10);
      await trigger.focus();
      await tooltip.waitFor();
      await page.keyboard.press("Escape");
      await tooltip.waitFor({ state: "hidden" });
      assert.equal(
        await trigger.evaluate((node) => node === document.activeElement),
        true,
        "Escape leaves focus on the term trigger"
      );
      await page.keyboard.press("Enter");
      await tooltip.waitFor();
      await page.keyboard.press("Enter");
      await tooltip.waitFor({ state: "hidden" });

      // Library page converted file-format glossary blurb.
      await page.goto(`${url}/next/library`);
      await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
      const bamTrigger = page.getByRole("button", { name: "BAM", exact: true });
      await bamTrigger.click();
      const bamTooltip = page.getByRole("tooltip");
      await bamTooltip.waitFor();
      assert.match(await bamTooltip.innerText(), /Compressed binary file holding every sequencing read/);
      await page.keyboard.press("Escape");
      await bamTooltip.waitFor({ state: "hidden" });
    });

    // Flow B: Reference genomes footnote tooltips (installed mode).
    await withPage(browser, { viewport: { width: 1280, height: 800 }, colorScheme: "light" }, async (page) => {
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
      await page.route("**/api/next/references", (route) =>
        route.fulfill({
          json: {
            status: {
              referenceLibrary: { path: "/fixtures/reference", exists: true },
              referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
              genomes: [],
              annotationDatabases: [],
            },
            listing: { genomes: [] },
            folders: { state: "ready", missing: [], canCreate: false },
            downloadsAvailable: true,
            removalAllowed: false,
          },
        })
      );
      await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Reference genomes", exact: true }).waitFor();
      assert.equal(await page.locator("details.ref-basics").count(), 0);
      const refTrigger = page.getByRole("button", { name: "Reference genome", exact: true });
      await refTrigger.hover();
      const refTooltip = page.getByRole("tooltip");
      await refTooltip.waitFor();
      assert.match(await refTooltip.innerText(), /coordinate map/);
      await page.keyboard.press("Escape");
      await refTooltip.waitFor({ state: "hidden" });

      const buildTrigger = page.getByRole("button", { name: "Genome build", exact: true });
      await buildTrigger.click();
      await refTooltip.waitFor();
      assert.match(await refTooltip.innerText(), /GRCh37/);
      await page.keyboard.press("Escape");
      await refTooltip.waitFor({ state: "hidden" });
      assert.equal(
        await page
          .getByRole("link", { name: "Reference genomes, coordinates and liftover", exact: true })
          .getAttribute("href"),
        "/next/learn/reference"
      );
    });

    // Flow C: Touch tap toggle, outside-tap dismissal, viewport clamping, and dark theme on a narrow screen.
    await withPage(
      browser,
      { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, colorScheme: "dark" },
      async (page) => {
        await page.goto(`${url}/next/task/haplogroups`);
        const lineage = page.getByRole("region", { name: "Lineage", exact: true });
        await lineage.waitFor();
        const trigger = lineage.getByRole("button", { name: "Haplogroup", exact: true });
        const tooltip = lineage.getByRole("tooltip");

        await trigger.tap();
        await tooltip.waitFor();
        assert.equal(await trigger.getAttribute("aria-expanded"), "true");
        assert.match(await tooltip.innerText(), /Sharing a branch does not mean two people are closely related/);

        const bounds = await tooltip.boundingBox();
        assert.ok(
          bounds && bounds.x >= 0 && bounds.x + bounds.width <= 390 && bounds.y >= 0 && bounds.y + bounds.height <= 844,
          "Tooltip stays clamped inside narrow mobile viewport"
        );

        // Tapping the trigger again toggles the tooltip closed.
        await trigger.tap();
        await tooltip.waitFor({ state: "hidden" });
        assert.equal(await trigger.getAttribute("aria-expanded"), "false");

        // Tapping outside closes an open tooltip.
        await trigger.tap();
        await tooltip.waitFor();
        await lineage.getByRole("heading", { name: "Lineage", exact: true }).tap();
        await tooltip.waitFor({ state: "hidden" });
      }
    );
  }
);
