import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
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

    // Flow A: Desktop fine-pointer hover (including pointer onto tooltip), click pin/toggle,
    // outside click, aria-describedby toggling, Escape->Tab without reopening, and real Tab/Space/Enter.
    await withPage(browser, { viewport: { width: 1280, height: 800 }, colorScheme: "light" }, async (page) => {
      await page.goto(`${url}/next/task/haplogroups`);
      const lineage = page.getByRole("region", { name: "Lineage", exact: true });
      await lineage.waitFor();
      assert.equal(await lineage.locator("details.guided-more").count(), 0);

      const trigger = lineage.getByRole("button", { name: "Haplogroup", exact: true });
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");
      assert.equal(await trigger.getAttribute("aria-describedby"), null, "Collapsed button omits aria-describedby");

      const tooltip = lineage.getByRole("tooltip");
      await tooltip.waitFor({ state: "hidden" });

      // Desktop hover opens tooltip, moving pointer onto the tooltip keeps it open, pointer leave closes it.
      await trigger.hover();
      await tooltip.waitFor();
      const tooltipId = await trigger.getAttribute("aria-describedby");
      assert.ok(tooltipId, "Visible trigger exposes aria-describedby");
      assert.equal(await tooltip.getAttribute("id"), tooltipId);
      assert.equal(await trigger.getAttribute("aria-expanded"), "true");
      assert.match(await tooltip.innerText(), /A haplogroup is a branch of the human lineage tree/);

      const tipBox = await tooltip.boundingBox();
      assert.ok(tipBox, "Tooltip has measurable bounding box");
      await page.mouse.move(tipBox.x + tipBox.width / 2, tipBox.y + tipBox.height / 2);
      assert.equal(await tooltip.isVisible(), true, "Moving pointer onto the tooltip keeps it open");

      await page.mouse.move(10, 10);
      await tooltip.waitFor({ state: "hidden" });
      assert.equal(await trigger.getAttribute("aria-expanded"), "false");
      assert.equal(await trigger.getAttribute("aria-describedby"), null);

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

      // Escape while hovered+focused followed by real Tab away must NOT reopen the tooltip.
      await page.mouse.click(10, 10);
      await trigger.hover();
      await tooltip.waitFor();
      await trigger.focus();
      await page.keyboard.press("Escape");
      await tooltip.waitFor({ state: "hidden" });
      assert.equal(
        await trigger.evaluate((node) => node === document.activeElement),
        true,
        "Escape leaves focus on the term trigger"
      );
      await page.keyboard.press("Tab");
      assert.equal(
        await trigger.evaluate((node) => node === document.activeElement),
        false,
        "Tab moves focus away from the trigger"
      );
      assert.equal(
        await tooltip.isVisible(),
        false,
        "Tabbing away from a hovered dismissed trigger does not reopen it"
      );

      // Real keyboard Tab back onto trigger (with pointer away) opens tooltip; Space and Enter toggle it.
      await page.mouse.move(10, 10);
      await page.keyboard.press("Shift+Tab");
      assert.equal(
        await trigger.evaluate((node) => node === document.activeElement),
        true,
        "Shift+Tab returns focus to the term trigger"
      );
      await tooltip.waitFor();
      await page.keyboard.press("Space");
      await tooltip.waitFor({ state: "hidden" });
      await page.keyboard.press("Space");
      await tooltip.waitFor();
      await page.keyboard.press("Enter");
      await tooltip.waitFor({ state: "hidden" });
      await page.keyboard.press("Enter");
      await tooltip.waitFor();
      await page.keyboard.press("Escape");
      await tooltip.waitFor({ state: "hidden" });

      // Library page converted file-format glossary blurb (accurate BAM & FASTQ definitions).
      await page.goto(`${url}/next/library`);
      await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
      const bamTrigger = page.getByRole("button", { name: "BAM", exact: true });
      await bamTrigger.click();
      const bamTooltip = page.getByRole("tooltip");
      await bamTooltip.waitFor();
      const bamText = await bamTooltip.innerText();
      assert.match(bamText, /Compressed binary file holding sequencing reads/);
      assert.doesNotMatch(bamText, /\bevery sequencing read\b/i);
      await page.keyboard.press("Escape");
      await bamTooltip.waitFor({ state: "hidden" });

      const fastqTrigger = page.getByRole("button", { name: "FASTQ", exact: true });
      await fastqTrigger.click();
      await bamTooltip.waitFor();
      const fastqText = await bamTooltip.innerText();
      assert.match(fastqText, /Text file \(often compressed\) direct from basecalling/);
      await page.keyboard.press("Escape");
      await bamTooltip.waitFor({ state: "hidden" });
    });

    // Flow B: The exact-reference requirement stays visible; Build help explains model differences.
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
      await page.getByText(/needs the exact reference to read a CRAM/i).waitFor();
      assert.equal(await page.getByText(/will not work for a CRAM/i).isVisible(), false);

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
      assert.match(await refTooltip.innerText(), /Different builds number positions differently/);
      assert.match(await refTooltip.innerText(), /A different model from the same build will not work for a CRAM/);
      await page.keyboard.press("Escape");
      await refTooltip.waitFor({ state: "hidden" });
      assert.equal(
        await page
          .getByRole("link", { name: "Reference genomes, coordinates and liftover", exact: true })
          .getAttribute("href"),
        "/next/learn/reference"
      );
    });

    // Flow C: Touch tap toggle, 44px touch targets, outside-tap dismissal, viewport clamping, and dark theme.
    await withPage(
      browser,
      { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, colorScheme: "dark" },
      async (page) => {
        await page.goto(`${url}/next/task/haplogroups`);
        const lineage = page.getByRole("region", { name: "Lineage", exact: true });
        await lineage.waitFor();
        const trigger = lineage.getByRole("button", { name: "Haplogroup", exact: true });
        const tooltip = lineage.getByRole("tooltip");

        const triggerBounds = await trigger.boundingBox();
        assert.ok(triggerBounds && triggerBounds.height >= 44, "Touch tooltip trigger meets 44px minimum height");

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

    // Flow D: Short viewport clamps tall definitions inside viewport height with scroll overflow.
    await withPage(browser, { viewport: { width: 360, height: 150 }, colorScheme: "light" }, async (page) => {
      await page.goto(`${url}/next/task/haplogroups`);
      const lineage = page.getByRole("region", { name: "Lineage", exact: true });
      await lineage.waitFor();
      const trigger = lineage.getByRole("button", { name: "Haplogroup", exact: true });
      await trigger.scrollIntoViewIfNeeded();
      await trigger.click();
      const tooltip = lineage.getByRole("tooltip");
      await tooltip.waitFor();
      const bounds = await tooltip.boundingBox();
      assert.ok(
        bounds && bounds.x >= 0 && bounds.x + bounds.width <= 360 && bounds.y >= 0 && bounds.y + bounds.height <= 150,
        `Tall definition must fit inside short 150px viewport, got ${JSON.stringify(bounds)}`
      );
      const overflowY = await tooltip.evaluate((node) => globalThis.getComputedStyle(node).overflowY);
      assert.equal(overflowY, "auto");
    });

    // Flow E: Learn lesson glossary terms (/next/learn/sequencing/sample) show hover glossary tooltips,
    // and Further reading external links open in a browser tab without "Couldn’t open this page in your browser."
    await withPage(browser, { viewport: { width: 1280, height: 900 }, colorScheme: "light" }, async (page) => {
      await page.addInitScript(() => {
        globalThis.__openedExternalUrls = [];
        globalThis.open = (href) => {
          globalThis.__openedExternalUrls.push(String(href));
          return null;
        };
      });
      await page.goto(`${url}/next/learn/sequencing/sample`);
      const sampleSection = page.locator("section#sample");
      await sampleSection.waitFor();
      const fastqTerm = sampleSection.getByRole("link", { name: "FASTQ", exact: true });
      await fastqTerm.hover();
      const fastqTooltip = sampleSection.getByRole("tooltip");
      await fastqTooltip.waitFor();
      assert.ok((await fastqTooltip.innerText()).trim().length > 10, "FASTQ hover tooltip shows glossary definition");
      await page.keyboard.press("Escape");
      await fastqTooltip.waitFor({ state: "hidden" });

      const wavesButton = page.getByRole("button", { name: "waves of DNA testing", exact: true });
      await wavesButton.scrollIntoViewIfNeeded();
      await wavesButton.click();
      const opened = await page.evaluate(() => globalThis.__openedExternalUrls);
      assert.deepEqual(opened, ["https://h600.org/wiki/Waves"]);
      assert.equal(await page.getByText("Couldn’t open this page in your browser.").count(), 0);
    });

    // Flow F: Person page removes the stray mixed-files .source-lesson footer and places
    // glossary hover tooltips directly on file-type pills (CRAM, BAM, FASTQ, VCF, MICROARRAY).
    await withPage(browser, { viewport: { width: 1280, height: 900 }, colorScheme: "dark" }, async (page) => {
      const personId = "a".repeat(32);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      });
      await page.route("**/v1/library?include_unlisted=1", (route) =>
        route.fulfill({
          json: {
            people: [
              {
                id: personId,
                name: "Mahyar",
                files: [
                  {
                    id: "1".repeat(64),
                    name: "sample.cram",
                    location: "/fixture/sample.cram",
                    kind: "CRAM",
                    size_bytes: 20_000_000_000,
                    status: "ready",
                    build: "GRCh38",
                  },
                  {
                    id: "2".repeat(64),
                    name: "kit_23andme.txt",
                    location: "/fixture/kit_23andme.txt",
                    kind: "RAW",
                    size_bytes: 16_000_000,
                    status: "ready",
                    build: "GRCh37",
                  },
                  {
                    id: "3".repeat(64),
                    name: "calls.vcf.gz",
                    location: "/fixture/calls.vcf.gz",
                    kind: "VCF",
                    size_bytes: 500_000_000,
                    status: "ready",
                    build: "GRCh38",
                  },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.goto(`${url}/next/people/mahyar-${slugFor(personId)}`);
      await page.getByRole("heading", { name: "Mahyar", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(await page.locator("p.source-lesson").count(), 0, "No stray mixed-files footer strip under Files");

      const microarrayTag = page.getByRole("link", { name: "MICROARRAY", exact: true });
      await microarrayTag.hover();
      const chipTooltip = page.getByRole("tooltip");
      await chipTooltip.waitFor();
      assert.ok((await chipTooltip.innerText()).trim().length > 10, "MICROARRAY tag shows glossary tooltip");
      await page.keyboard.press("Escape");
      await chipTooltip.waitFor({ state: "hidden" });

      const vcfTag = page.getByRole("link", { name: "VCF", exact: true });
      await vcfTag.hover();
      await page.getByRole("tooltip").waitFor();
    });

    // Flow G: "Reads mapped" in SequencingDetails shows its glossary tooltip on hover/focus
    // and "mapped" appears in /next/learn/glossary.
    await withPage(browser, { viewport: { width: 1280, height: 860 }, colorScheme: "light" }, async (page) => {
      await page.route("**/v1/library*", (route) =>
        route.fulfill({
          json: {
            people: [
              {
                id: "alice",
                name: "Alice",
                files: [
                  {
                    id: "mapped-bam",
                    name: "mapped.bam",
                    kind: "BAM",
                    location: "/fixture/alice/mapped.bam",
                    size_bytes: 4096,
                    status: "ready",
                    build: "GRCh38",
                    ref: "hs38DH",
                    depth: 32.1,
                    coverage: {
                      job_id: "mapped-coverage",
                      scope: "whole_file",
                      sampled: false,
                      depth_method: "read_counts",
                      breadth_method: "exact",
                      mean_depth: 32.1,
                      mapped_pct: 99.1,
                      read_length: 150,
                      paired: true,
                      chromosomes: [{ name: "chr1", depth: 32.1, breadth_pct: 99.3 }],
                    },
                  },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.goto(`${url}/next/people/${slugFor("alice")}`);
      const coverage = page.getByRole("region", { name: "Coverage", exact: true });
      // #2907 ann-0da03122 hides person sequencing facts behind a collapsed disclosure.
      const sequencingDetails = coverage.locator("details").filter({ hasText: "Sequencing details" });
      assert.equal(await sequencingDetails.evaluate((details) => details.open), false);
      const mappedTrigger = coverage.getByRole("button", { name: "Reads mapped", exact: true });
      assert.equal(await mappedTrigger.isVisible(), false);
      await sequencingDetails.locator("summary").click();
      assert.equal(await sequencingDetails.evaluate((details) => details.open), true);
      await mappedTrigger.waitFor();
      await mappedTrigger.hover();
      const mappedTooltip = coverage.getByRole("tooltip");
      await mappedTooltip.waitFor();
      assert.match(await mappedTooltip.innerText(), /Share of sequencing reads that aligned to a position/);
      await page.mouse.move(10, 10);
      await mappedTooltip.waitFor({ state: "hidden" });

      await mappedTrigger.focus();
      await mappedTooltip.waitFor();
      assert.match(await mappedTooltip.innerText(), /reference genome/);
      await page.keyboard.press("Escape");
      await mappedTooltip.waitFor({ state: "hidden" });

      await page.goto(`${url}/next/learn/glossary#term-mapped`);
      const entry = page.locator("#term-mapped");
      await entry.waitFor();
      await entry.getByRole("link", { name: "Reads mapped", exact: true }).waitFor();
      assert.match(await entry.innerText(), /Share of sequencing reads that aligned to a position/);
      assert.match(await entry.innerText(), /Blood samples usually map above 98%/);
    });
  }
);
