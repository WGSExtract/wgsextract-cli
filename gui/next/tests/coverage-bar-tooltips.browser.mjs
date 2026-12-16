import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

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
  { name: "chrUn", depth: 1_000, breadth_pct: 84.2 },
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

async function openCoveragePage(t, options = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const context = await browser.newContext({
    viewport: { width: 1280, height: 860 },
    ...options,
  });
  t.after(() => context.close());
  const page = await context.newPage();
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
  "#2742: hovering coverage bars shows instant clamped tooltips for edge, sampled, and clipped chromosomes",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 1280, height: 860 };
    const { page, coverage } = await openCoveragePage(t, { viewport });
    const plotRegion = coverage.getByRole("region", { name: "Nuclear chromosomes", exact: true });
    const chr1 = coverage.getByRole("img", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrY = coverage.getByRole("img", { name: "chrY: 15.6×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrUn = coverage.getByRole("img", { name: "chrUn: 1,000× (above chart scale)" }); // locator-guard: dynamic — fixture clipped chromosome bar label
    const tooltip = page.getByRole("tooltip");

    // Native browser title attribute must be replaced by the instant styled tooltip.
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
      chr1TipBox.y + chr1TipBox.height <= chr1BarBox.y + 1,
      `chr1 tooltip bottom (${chr1TipBox.y + chr1TipBox.height}) anchors above bar (${chr1BarBox.y})`
    );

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

    // Hover clipped bar (chrUn): reveals true depth and clipped scale note, still clamped.
    await chrUn.hover();
    await tooltip.waitFor();
    const chrUnText = await tooltip.innerText();
    assert.match(chrUnText, /\bchrUn\b/);
    assert.match(chrUnText, /1,000×/);
    assert.match(chrUnText, /84\.2%/);
    assert.match(chrUnText, /Above chart scale/);
    const chrUnTipBox = await tooltip.boundingBox();
    assertInsideViewport(chrUnTipBox, viewport, 0, "chrUn tooltip");
    assert.ok(
      chrUnTipBox.x + chrUnTipBox.width <= plotBox.x + plotBox.width + 1,
      "chrUn tooltip stays clamped inside plot right edge"
    );

    // Respect --dev-build-bar-height when the bar sits near the bottom or tooltip flips below.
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

    // Moving pointer off the plot hides the tooltip and clears aria-describedby.
    await coverage.getByRole("heading", { name: "Coverage", exact: true }).hover();
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chrUn.getAttribute("aria-describedby"), null);

    // Switching to sampled coverage without breadth shows estimated depth and omits breadth row.
    await coverage.getByLabel("Sequencing file").selectOption("sampled-bam");
    const sampledChr1 = coverage.getByRole("img", { name: "chr1: ≈ 28.7×" }); // locator-guard: dynamic — fixture sampled chromosome depth bar label
    await sampledChr1.hover();
    await tooltip.waitFor();
    const sampledText = await tooltip.innerText();
    assert.match(sampledText, /\bchr1\b/);
    assert.match(sampledText, /≈ 28\.7×/);
    assert.doesNotMatch(sampledText, /Bases covered/);
  }
);

test(
  "#2742: keyboard Tab focus opens bar tooltip and Escape dismisses without reopening on blur",
  { timeout: 45_000 },
  async (t) => {
    const { page, coverage } = await openCoveragePage(t);
    const plotRegion = coverage.getByRole("region", { name: "Nuclear chromosomes", exact: true });
    const chr1 = coverage.getByRole("img", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chr2 = coverage.getByRole("img", { name: "chr2: 33.2×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const tooltip = page.getByRole("tooltip");

    await plotRegion.focus();
    await page.keyboard.press("Tab");
    assert.equal(
      await chr1.evaluate((el) => el === document.activeElement),
      true,
      "First Tab from plot region focuses chr1 bar"
    );
    await tooltip.waitFor();
    const tooltipId = await tooltip.getAttribute("id");
    assert.ok(tooltipId);
    assert.equal(await chr1.getAttribute("aria-describedby"), tooltipId);
    assert.match(await tooltip.innerText(), /\bchr1\b/);
    assert.match(await tooltip.innerText(), /31\.4×/);

    // Tab moves focus and tooltip to chr2.
    await page.keyboard.press("Tab");
    assert.equal(await chr2.evaluate((el) => el === document.activeElement), true, "Next Tab focuses chr2 bar");
    await tooltip.waitFor();
    assert.equal(await chr1.getAttribute("aria-describedby"), null);
    assert.equal(await chr2.getAttribute("aria-describedby"), tooltipId);
    assert.match(await tooltip.innerText(), /\bchr2\b/);
    assert.match(await tooltip.innerText(), /33\.2×/);

    // Escape dismisses the tooltip while keeping focus on chr2, and clears aria-describedby.
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await chr2.getAttribute("aria-describedby"), null);
    assert.equal(await chr2.evaluate((el) => el === document.activeElement), true, "Escape keeps focus on chr2");

    // Blurring chr2 must NOT reopen the tooltip.
    await chr2.evaluate((el) => el.blur());
    assert.equal(await tooltip.count(), 0);
    assert.equal(await chr2.getAttribute("aria-describedby"), null);
  }
);

test(
  "#2742: mobile touch tap toggles, switches, clamps, and dismisses coverage bar tooltips on outside tap",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 390, height: 844 };
    const { page, coverage } = await openCoveragePage(t, { viewport, hasTouch: true });
    const chr1 = coverage.getByRole("img", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chr2 = coverage.getByRole("img", { name: "chr2: 33.2×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrUn = coverage.getByRole("img", { name: "chrUn: 1,000× (above chart scale)" }); // locator-guard: dynamic — fixture clipped chromosome bar label
    const tooltip = page.getByRole("tooltip");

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

    // Scroll far-right clipped bar into view, tap to open, check viewport clamp, then tap outside to dismiss.
    await chrUn.scrollIntoViewIfNeeded();
    await chrUn.tap();
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /\bchrUn\b/);
    assert.match(await tooltip.innerText(), /Above chart scale/);
    assertInsideViewport(await tooltip.boundingBox(), viewport, 0, "mobile chrUn tooltip");

    await coverage.getByRole("heading", { name: "Coverage", exact: true }).tap();
    await tooltip.waitFor({ state: "hidden" });
  }
);
