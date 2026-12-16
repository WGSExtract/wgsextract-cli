import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const longClippedName = "chrUn_KI270742v1_long_unplaced_contig_0001";

const exactChromosomes = [
  { name: "chr1", depth: 31.4, breadth_pct: 99.3 },
  { name: "chr2", depth: 33.2, breadth_pct: 99.1 },
  ...Array.from({ length: 20 }, (_, i) => ({
    name: `chr${i + 3}`,
    depth: 32 + ((i * 7) % 5) - 2,
    breadth_pct: 98.5,
  })),
  { name: "chrX", depth: 17.8, breadth_pct: 97.4 },
  { name: "chrY", depth: 15.6, breadth_pct: 52.1 },
  { name: longClippedName, depth: 1_000, breadth_pct: 84.2 },
  { name: "chrM", depth: 2_140, breadth_pct: 100 },
];

const sampledChromosomes = [
  { name: "chr1", depth: 28.7 },
  ...Array.from({ length: 21 }, (_, i) => ({
    name: `chr${i + 2}`,
    depth: 30 + ((i * 5) % 4) - 1,
  })),
  { name: "chrX", depth: 14.5 },
  { name: "chrY", depth: 13.9 },
];

const fixturePeople = [
  {
    id: "alice",
    name: "Alice",
    files: [
      {
        id: "exact-bam",
        name: "exact.bam",
        kind: "BAM",
        location: "/fixture/alice/exact.bam",
        size_bytes: 4096,
        status: "ready",
        build: "GRCh38",
        ref: "hs38DH",
        depth: 32.1,
        coverage: {
          job_id: "exact-coverage",
          scope: "whole_file",
          sampled: false,
          depth_method: "read_counts",
          breadth_method: "exact",
          mean_depth: 32.1,
          mapped_pct: 99.1,
          read_length: 150,
          paired: true,
          chromosomes: exactChromosomes,
        },
      },
      {
        id: "sampled-bam",
        name: "sampled.bam",
        kind: "BAM",
        location: "/fixture/alice/sampled.bam",
        size_bytes: 4096,
        status: "ready",
        build: "GRCh38",
        ref: "hs38DH",
        depth: 29.4,
        coverage: {
          job_id: "sampled-coverage",
          scope: "whole_file",
          sampled: true,
          depth_method: "sampled_windows",
          mean_depth: 29.4,
          mapped_pct: 97.8,
          read_length: 148.8,
          paired: true,
          chromosomes: sampledChromosomes,
        },
      },
    ],
  },
];

async function openCoveragePage(t, options = {}, { installClock = false } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const context = await browser.newContext({
    viewport: { width: 1280, height: 860 },
    ...options,
  });
  t.after(() => context.close());
  const page = await context.newPage();
  if (installClock) await page.clock.install();
  await page.route("**/v1/library", (route) => route.fulfill({ json: { people: fixturePeople, unassigned: [] } }));
  await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.goto(`${url}/next/people/${slugFor("alice")}`);
  const coverage = page.getByRole("region", { name: "Coverage", exact: true });
  await coverage.getByRole("region", { name: "Nuclear chromosomes", exact: true }).waitFor();
  return { page, coverage };
}

function assertInsideViewport(bounds, viewport, bottomReserve = 0, label = "tooltip") {
  assert.ok(bounds, `Expected ${label} bounding box`);
  assert.ok(bounds.x >= 0, `Expected ${label} x (${bounds.x}) >= 0`);
  assert.ok(
    bounds.x + bounds.width <= viewport.width,
    `Expected ${label} right (${bounds.x + bounds.width}) <= ${viewport.width}`
  );
  assert.ok(bounds.y >= 0, `Expected ${label} y (${bounds.y}) >= 0`);
  assert.ok(
    bounds.y + bounds.height <= viewport.height - bottomReserve,
    `Expected ${label} bottom (${bounds.y + bounds.height}) <= ${viewport.height - bottomReserve}`
  );
}

test(
  "#2742: hovering coverage bars shows instant hoverable clamped tooltips for edge, sampled, and long clipped chromosomes",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 1280, height: 860 };
    const { page, coverage } = await openCoveragePage(t, { viewport }, { installClock: true });
    const plotRegion = coverage.getByRole("region", { name: "Nuclear chromosomes", exact: true });
    const chr1 = coverage.getByRole("button", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrY = coverage.getByRole("button", { name: "chrY: 15.6×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrUn = coverage.getByRole("button", { name: `${longClippedName}: 1,000× (above chart scale)` }); // locator-guard: dynamic — fixture clipped chromosome bar label
    const tooltip = page.getByRole("tooltip");

    // Native browser title attribute must be replaced by the instant styled tooltip on a native button.
    assert.equal(await chr1.getAttribute("title"), null);
    assert.equal(await chr1.getAttribute("aria-describedby"), null);

    // Hover far-left bar (chr1): instant tooltip with name, depth, breadth, active highlight, and horizontal clamping.
    await chr1.hover();
    await tooltip.waitFor();
    const tooltipId = await tooltip.getAttribute("id");
    assert.ok(tooltipId, "Expected tooltip id");
    assert.equal(await chr1.getAttribute("aria-describedby"), tooltipId);
    assert.equal(await chrY.getAttribute("aria-describedby"), null);
    assert.equal(await chr1.getAttribute("data-active"), "true");

    const chr1Text = await tooltip.innerText();
    assert.match(chr1Text, /\bchr1\b/);
    assert.match(chr1Text, /Mean depth/);
    assert.match(chr1Text, /31\.4×/);
    assert.match(chr1Text, /Bases covered/);
    assert.match(chr1Text, /99\.3%/);
    assert.doesNotMatch(chr1Text, /Above chart scale/);

    const plotBox = await plotRegion.boundingBox();
    const chr1BarBox = await chr1.boundingBox();
    const chr1TipBox = await tooltip.boundingBox();
    assertInsideViewport(chr1TipBox, viewport, 0, "chr1 tooltip");
    assert.ok(plotBox && chr1BarBox && chr1TipBox);
    assert.ok(chr1TipBox.x >= plotBox.x - 1, `chr1 tooltip (${chr1TipBox.x}) stays inside plot left (${plotBox.x})`);
    assert.ok(
      chr1TipBox.y >= Math.max(chr1BarBox.y + chr1BarBox.height, plotBox.y + plotBox.height) - 1,
      `chr1 tooltip top (${chr1TipBox.y}) anchors below bar graph (${Math.max(chr1BarBox.y + chr1BarBox.height, plotBox.y + plotBox.height)})`
    );

    // WCAG 1.4.13: moving pointer across the gap onto the tooltip keeps it open past the leave grace period.
    assert.equal(
      await tooltip.evaluate((el) => globalThis.getComputedStyle(el).pointerEvents),
      "auto",
      "Tooltip accepts pointer hover"
    );
    await tooltip.hover();
    await page.clock.runFor(300);
    assert.equal(await tooltip.isVisible(), true, "Tooltip remains open while hovered");
    assert.match(await tooltip.innerText(), /\bchr1\b/);

    // Moving pointer off the tooltip hides it after the short grace timer and clears aria-describedby.
    await coverage.getByRole("heading", { name: "Coverage", exact: true }).hover();
    await page.clock.runFor(250);
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chr1.getAttribute("aria-describedby"), null);

    // Glide to far-right bar (chrY): moves immediately and stays clamped inside plot & viewport.
    await chrY.hover();
    await tooltip.waitFor();
    assert.equal(await chrY.getAttribute("aria-describedby"), tooltipId);
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
    assert.equal(await chrY.getAttribute("data-active"), "true");
    assert.equal(await chr1.getAttribute("data-active"), null);

    const chrYText = await tooltip.innerText();
    assert.match(chrYText, /\bchrY\b/);
    assert.match(chrYText, /15\.6×/);
    assert.match(chrYText, /52\.1%/);
    const chrYTipBox = await tooltip.boundingBox();
    assertInsideViewport(chrYTipBox, viewport, 0, "chrY tooltip");
    assert.ok(
      chrYTipBox.x + chrYTipBox.width <= plotBox.x + plotBox.width + 1,
      `chrY tooltip right (${chrYTipBox.x + chrYTipBox.width}) stays inside plot right (${plotBox.x + plotBox.width})`
    );

    // Hover clipped bar with a long contig name: wraps cleanly, reveals true depth & clipped note, stays clamped.
    await chrUn.hover();
    await tooltip.waitFor();
    const chrUnText = await tooltip.innerText();
    assert.ok(chrUnText.includes(longClippedName), "Expected full long contig identifier in tooltip");
    assert.match(chrUnText, /1,000×/);
    assert.match(chrUnText, /84\.2%/);
    assert.match(chrUnText, /Above chart scale/);
    const chrUnTipBox = await tooltip.boundingBox();
    assertInsideViewport(chrUnTipBox, viewport, 0, "chrUn tooltip");
    assert.ok(
      chrUnTipBox.x + chrUnTipBox.width <= plotBox.x + plotBox.width + 1,
      "chrUn tooltip stays clamped inside plot right edge"
    );
    assert.equal(
      await tooltip.evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
      true,
      "Long contig identifier wraps without horizontal overflow inside tooltip"
    );

    // Respect --dev-build-bar-height and max-block-size in a short viewport.
    await page.evaluate(() => {
      document.documentElement.style.setProperty("--dev-build-bar-height", "22px");
    });
    await page.setViewportSize({ width: 1280, height: 220 });
    await chrUn.scrollIntoViewIfNeeded();
    await chrUn.hover();
    await tooltip.waitFor();
    const constrainedBox = await tooltip.boundingBox();
    assertInsideViewport(constrainedBox, { width: 1280, height: 220 }, 22, "dev-bar constrained tooltip");
    await page.setViewportSize(viewport);
    await page.evaluate(() => {
      document.documentElement.style.removeProperty("--dev-build-bar-height");
    });

    // Switching to sampled coverage without breadth shows estimated depth and omits breadth row.
    await coverage.getByLabel("Sequencing file").selectOption("sampled-bam");
    const sampledChr1 = coverage.getByRole("button", { name: "chr1: ≈ 28.7×" }); // locator-guard: dynamic — fixture sampled chromosome depth bar label
    await sampledChr1.hover();
    await tooltip.waitFor();
    const sampledText = await tooltip.innerText();
    assert.match(sampledText, /\bchr1\b/);
    assert.match(sampledText, /≈ 28\.7×/);
    assert.doesNotMatch(sampledText, /Bases covered/);
  }
);

test(
  "#2742: latest deliberate input wins across hover -> Escape -> Tab, Enter/Space toggles, touch pin over stale hover, and blur",
  { timeout: 45_000 },
  async (t) => {
    const { page, coverage } = await openCoveragePage(t, { hasTouch: true });
    const chr1 = coverage.getByRole("button", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chr2 = coverage.getByRole("button", { name: "chr2: 33.2×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const tooltip = page.getByRole("tooltip");

    // Hover chr1 and keep the pointer stationary on chr1 through Escape -> Tab to chr2.
    await chr1.hover();
    await tooltip.waitFor();
    const tooltipId = await tooltip.getAttribute("id");
    assert.ok(tooltipId);
    assert.match(await tooltip.innerText(), /\bchr1\b/);

    await chr1.focus();
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
    assert.equal(await chr1.evaluate((el) => el === document.activeElement), true, "Escape keeps focus on chr1");

    // Pressing Tab to chr2 while pointer stays stationary on chr1 opens chr2 and never reopens chr1.
    await page.keyboard.press("Tab");
    assert.equal(await chr2.evaluate((el) => el === document.activeElement), true, "Tab moves focus to chr2");
    await tooltip.waitFor();
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
    assert.equal(await chr2.getAttribute("aria-describedby"), tooltipId);
    assert.match(await tooltip.innerText(), /\bchr2\b/);
    assert.match(await tooltip.innerText(), /33\.2×/);

    // Enter toggles the focused bar's tooltip off and back on without reopening stale hover on chr1.
    await page.keyboard.press("Enter");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chr2.getAttribute("aria-describedby"), null);

    await page.keyboard.press("Enter");
    await tooltip.waitFor();
    assert.equal(await chr2.getAttribute("aria-describedby"), tooltipId);
    assert.match(await tooltip.innerText(), /\bchr2\b/);

    // Space also toggles the native button tooltip off and back on cleanly.
    await page.keyboard.press("Space");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chr2.getAttribute("aria-describedby"), null);

    await page.keyboard.press("Space");
    await tooltip.waitFor();
    assert.equal(await chr2.getAttribute("aria-describedby"), tooltipId);
    assert.match(await tooltip.innerText(), /\bchr2\b/);

    // Escape dismisses chr2 and blurring chr2 must NOT reopen chr2 or stale-hovered chr1.
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    await chr2.evaluate((el) => el.blur());
    assert.equal(await tooltip.count(), 0);
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
    assert.equal(await chr2.getAttribute("aria-describedby"), null);

    // Touch pin on chr2 beats an active hover on chr1 (stationary pointer).
    await coverage.getByRole("heading", { name: "Coverage", exact: true }).hover();
    await chr1.hover();
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /\bchr1\b/);
    await chr2.tap();
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /\bchr2\b/);
    assert.equal(await chr2.getAttribute("aria-describedby"), tooltipId);
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
  }
);

test(
  "#2742: mobile coarse-pointer bars enforce 44px touch targets, tap toggles, hides when scrolled out of plot, and dismisses on outside tap",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 390, height: 844 };
    const { page, coverage } = await openCoveragePage(t, { viewport, hasTouch: true, isMobile: true });
    const plotRegion = coverage.getByRole("region", { name: "Nuclear chromosomes", exact: true });
    const chr1 = coverage.getByRole("button", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chr2 = coverage.getByRole("button", { name: "chr2: 33.2×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrUn = coverage.getByRole("button", { name: `${longClippedName}: 1,000× (above chart scale)` }); // locator-guard: dynamic — fixture clipped chromosome bar label
    const tooltip = page.getByRole("tooltip");

    // Coarse-pointer bars meet the 44px touch-target minimum and scroll horizontally inside .plot-scroll.
    const chr1Box = await chr1.boundingBox();
    assert.ok(chr1Box && chr1Box.width >= 44, `Expected coarse-pointer bar width >= 44px, got ${chr1Box?.width}`);
    assert.equal(
      await plotRegion.evaluate((el) => el.scrollWidth > el.clientWidth),
      true,
      "Plot container scrolls horizontally at 390px with 44px touch targets"
    );

    // Tap chr1: pins tooltip and clamps inside 390px viewport.
    await chr1.tap();
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /\bchr1\b/);
    assert.match(await tooltip.innerText(), /31\.4×/);
    assert.match(await tooltip.innerText(), /99\.3%/);
    assertInsideViewport(await tooltip.boundingBox(), viewport, 0, "mobile chr1 tooltip");

    // Tapping another bar moves the pinned tooltip.
    await chr2.tap();
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /\bchr2\b/);
    assert.match(await tooltip.innerText(), /33\.2×/);
    assertInsideViewport(await tooltip.boundingBox(), viewport, 0, "mobile chr2 tooltip");

    // Tapping the same bar toggles the tooltip closed.
    await chr2.tap();
    await tooltip.waitFor({ state: "hidden" });

    // Scroll rightmost clipped bar into view and pin it, then scroll plot back to scrollLeft = 0 -> tooltip hides cleanly.
    await chrUn.scrollIntoViewIfNeeded();
    await chrUn.tap();
    await tooltip.waitFor();
    assert.ok((await tooltip.innerText()).includes(longClippedName));
    assert.match(await tooltip.innerText(), /Above chart scale/);
    assertInsideViewport(await tooltip.boundingBox(), viewport, 0, "mobile chrUn tooltip");

    await plotRegion.evaluate((el) => {
      el.scrollLeft = 0;
    });
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chrUn.getAttribute("aria-describedby"), null);

    // Tap chr1 to re-open, then tap outside to dismiss cleanly.
    await chr1.tap();
    await tooltip.waitFor();
    await coverage.getByRole("heading", { name: "Coverage", exact: true }).tap();
    await tooltip.waitFor({ state: "hidden" });
  }
);
