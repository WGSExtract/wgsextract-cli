import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, pressTab, slugFor } from "./browser.mjs";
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
  {
    id: "bob",
    name: "Bob",
    files: [
      {
        id: "male-bam",
        name: "male.bam",
        kind: "BAM",
        location: "/fixture/bob/male.bam",
        size_bytes: 4096,
        status: "ready",
        build: "GRCh38",
        ref: "hs38DH",
        depth: 32.1,
        sex_evidence: {
          value: "Male",
          method: "chrX/chrY depth",
          confidence: "high",
          declared: false,
        },
        coverage: {
          job_id: "male-coverage",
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
    ],
  },
  {
    id: "claire",
    name: "Claire",
    files: [
      {
        id: "female-bam",
        name: "female.bam",
        kind: "BAM",
        location: "/fixture/claire/female.bam",
        size_bytes: 4096,
        status: "ready",
        build: "GRCh38",
        ref: "hs38DH",
        depth: 31.8,
        sex_evidence: {
          value: "Female",
          method: "chrX/chrY depth",
          confidence: "high",
          declared: false,
        },
        coverage: {
          job_id: "female-coverage",
          scope: "whole_file",
          sampled: false,
          depth_method: "read_counts",
          breadth_method: "exact",
          mean_depth: 31.8,
          mapped_pct: 99.0,
          read_length: 150,
          paired: true,
          chromosomes: [
            { name: "chr1", depth: 31.4, breadth_pct: 99.3 },
            { name: "chr2", depth: 32.1, breadth_pct: 99.2 },
            { name: "chrX", depth: 31.2, breadth_pct: 98.9 },
            { name: "chrY", depth: 0.4, breadth_pct: 3.2 },
            { name: "chrUn", depth: 12.0, breadth_pct: 64.0 },
          ],
        },
      },
    ],
  },
  {
    id: "claire-bare",
    name: "Claire Bare",
    files: [
      {
        id: "female-bare-bam",
        name: "female-bare.bam",
        kind: "BAM",
        location: "/fixture/claire-bare/female-bare.bam",
        size_bytes: 4096,
        status: "ready",
        build: "GRCh37",
        ref: "hs37d5",
        depth: 31.8,
        sex_evidence: {
          value: "Female",
          method: "chrX/chrY depth",
          confidence: "high",
          declared: false,
        },
        coverage: {
          job_id: "female-bare-coverage",
          scope: "whole_file",
          sampled: false,
          depth_method: "read_counts",
          breadth_method: "exact",
          mean_depth: 31.8,
          mapped_pct: 99.0,
          read_length: 150,
          paired: true,
          chromosomes: [
            { name: "1", depth: 31.4, breadth_pct: 99.3 },
            { name: "2", depth: 32.1, breadth_pct: 99.2 },
            { name: "X", depth: 31.2, breadth_pct: 98.9 },
            { name: "Y", depth: 0.4, breadth_pct: 3.2 },
          ],
        },
      },
    ],
  },
];

async function openCoveragePage(t, options = {}, { installClock = false, personId = "alice" } = {}) {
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
  await page.goto(`${url}/next/people/${slugFor(personId)}`);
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
    // #2892: the hover bridge and tooltip are one semantic element, not a static event-handling shell.
    assert.equal(await tooltip.evaluate((el) => el.classList.contains("bar-tooltip-shell")), true);
    assert.equal(await tooltip.locator('[role="tooltip"]').count(), 0, "Tooltip roles must not be nested");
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
    assert.doesNotMatch(chrYText, /With male sex evidence/);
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
      await tooltip.locator(".bar-tooltip").evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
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
  "#3026: moving over a bar after scrolling it out and back restores its tooltip",
  { timeout: 45_000 },
  async (t) => {
    const { page, coverage } = await openCoveragePage(t, { viewport: { width: 1280, height: 220 } });
    const label = `${longClippedName}: 1,000× (above chart scale)`;
    const bar = coverage.getByRole("button", { name: label }); // locator-guard: dynamic — fixture clipped chromosome bar label
    const tooltip = page.getByRole("tooltip");
    await bar.evaluate((el) => el.scrollIntoView({ block: "center" }));
    const box = await bar.boundingBox();
    assert.ok(box);
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await tooltip.waitFor();

    await page.mouse.wheel(0, 200);
    await tooltip.waitFor({ state: "hidden" });
    await page.mouse.wheel(0, -200);
    await page.waitForFunction(
      ({ x, y, label }) => document.elementFromPoint(x, y)?.closest("button")?.getAttribute("aria-label") === label,
      { x, y, label }
    );
    await page.mouse.move(x, y + 3);
    assert.equal(await tooltip.isVisible(), true, "Moving within the bar must restore its tooltip");
    assert.ok((await tooltip.innerText()).includes(longClippedName));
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
    await pressTab(page);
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

test(
  "#2735: male sex-chromosome depth note appears only in chrX/chrY tooltips and the expandable chromosome details table, not as a front-line paragraph",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 1280, height: 860 };
    const { page, coverage } = await openCoveragePage(t, { viewport }, { personId: "bob" });
    const sexNote = "With male sex evidence, X and Y can have lower depth than the autosomes.";
    const chr1 = coverage.getByRole("button", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrX = coverage.getByRole("button", { name: "chrX: 17.8×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrY = coverage.getByRole("button", { name: "chrY: 15.6×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const tooltip = page.getByRole("tooltip");

    // Not rendered as a front-line paragraph in #person-coverage while details are collapsed.
    assert.equal(await coverage.locator(".coverage > p").filter({ hasText: sexNote }).count(), 0);
    assert.equal(await coverage.getByText(sexNote, { exact: true }).isVisible(), false);

    // Autosome bar tooltip omits the sex-chromosome depth note.
    await chr1.hover();
    await tooltip.waitFor();
    assert.doesNotMatch(await tooltip.innerText(), /With male sex evidence/);

    // chrX and chrY bar tooltips display the sex-chromosome depth note clamped inside viewport.
    for (const [label, bar] of [
      ["chrX", chrX],
      ["chrY", chrY],
    ]) {
      await bar.hover();
      await tooltip.waitFor();
      assert.ok((await tooltip.innerText()).includes(sexNote), `Expected sex note in ${label} tooltip`);
      assertInsideViewport(await tooltip.boundingBox(), viewport, 0, `${label} sex-note tooltip`);
    }

    // Dismiss tooltip before expanding Chromosome coverage disclosure.
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });

    // Expanding Chromosome coverage reveals the note inside the details disclosure.
    const disclosure = coverage.locator("details").filter({ hasText: "Chromosome coverage" });
    await disclosure.locator("summary").click();
    await disclosure.getByText(sexNote, { exact: true }).waitFor();
    await disclosure.getByRole("table", { name: "Chromosome coverage", exact: true }).waitFor();
    assert.equal(await disclosure.getByRole("link", { name: "Why female samples can show Y reads" }).count(), 0);
  }
);

test(
  "#2735: female residual chrY depth links to /next/learn/sequencing#female-y-coverage from chrY bar tooltip and Chromosome coverage table",
  { timeout: 45_000 },
  async (t) => {
    const viewport = { width: 1280, height: 860 };
    const { page, coverage } = await openCoveragePage(t, { viewport }, { personId: "claire" });
    const learnLinkLabel = "Why female samples can show Y reads";
    const chr1 = coverage.getByRole("button", { name: "chr1: 31.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrX = coverage.getByRole("button", { name: "chrX: 31.2×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const chrY = coverage.getByRole("button", { name: "chrY: 0.4×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    const tooltip = page.getByRole("tooltip");

    // Not shown as a front-line link when details are collapsed and no bar is hovered.
    assert.equal(await coverage.getByRole("link", { name: learnLinkLabel, exact: true }).isVisible(), false);

    // chr1 and chrX omit the female Y explainer link.
    for (const bar of [chr1, chrX]) {
      await bar.hover();
      await tooltip.waitFor();
      assert.equal(await tooltip.getByRole("link", { name: learnLinkLabel, exact: true }).count(), 0);
    }

    // Expanding Chromosome coverage table includes the female Y explainer note and link.
    const disclosure = coverage.locator("details").filter({ hasText: "Chromosome coverage" });
    await disclosure.locator("summary").click();
    const tableLink = disclosure.getByRole("link", { name: learnLinkLabel, exact: true });
    await tableLink.waitFor();
    assert.equal(await tableLink.getAttribute("href"), "/next/learn/sequencing#female-y-coverage");

    // Hovering chrY shows the explainer note and link in the tooltip; slow pointer movement (>200ms)
    // across the 8px bar-to-tooltip gap keeps the popup open (WCAG 1.4.13 bridge).
    await chrY.hover();
    await tooltip.waitFor();
    const chrYBox = await chrY.boundingBox();
    const tipBox = await tooltip.boundingBox();
    assert.ok(chrYBox && tipBox, "Expected chrY bar and tooltip bounding boxes");
    const midX = Math.max(tipBox.x + 8, Math.min(chrYBox.x + chrYBox.width / 2, tipBox.x + tipBox.width - 8));
    const gapMidY = (chrYBox.y + chrYBox.height + tipBox.y) / 2;
    await page.mouse.move(midX, gapMidY, { steps: 6 });
    await page.waitForTimeout(220);
    assert.equal(await tooltip.isVisible(), true, "Slow pointer pause in bar-to-tooltip gap keeps tooltip open");
    await page.mouse.move(midX, tipBox.y + tipBox.height / 2, { steps: 6 });
    await page.waitForTimeout(220);
    assert.equal(await tooltip.isVisible(), true, "Tooltip remains open after slow traversal onto tooltip");

    // Keyboard flow (with a trailing chrUn bar after chrY):
    // focus chrY -> Tab lands on the tooltip Learn link (not chrUn!) -> Shift+Tab returns to chrY ->
    // Tab back to Learn link -> Escape dismisses & returns focus to chrY ->
    // Tab from Learn link advances to chrUn -> focus chrY -> Tab + Enter navigates to #female-y-coverage.
    const chrUn = coverage.getByRole("button", { name: "chrUn: 12×" }); // locator-guard: dynamic — fixture chromosome depth bar label
    await page.mouse.move(10, 10);
    await tooltip.waitFor({ state: "hidden" });
    await chrY.focus();
    await tooltip.waitFor();
    await pressTab(page);
    const tipLink = tooltip.getByRole("link", { name: learnLinkLabel, exact: true });
    assert.equal(
      await tipLink.evaluate((el) => el === document.activeElement),
      true,
      "Tabbing from focused chrY bar moves keyboard focus onto the tooltip Learn link even when chrUn follows chrY"
    );
    await pressTab(page, { backward: true });
    assert.equal(
      await chrY.evaluate((el) => el === document.activeElement),
      true,
      "Shift+Tab from tooltip Learn link returns focus to chrY bar"
    );
    assert.equal(await tooltip.isVisible(), true, "Returning focus to chrY bar keeps tooltip open");
    await pressTab(page);
    assert.equal(await tipLink.evaluate((el) => el === document.activeElement), true);
    await page.keyboard.press("Escape");
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(
      await chrY.evaluate((el) => el === document.activeElement),
      true,
      "Escape from inside the tooltip returns focus to the chrY bar without reopening tooltip"
    );

    // Tabbing past the tooltip Learn link advances cleanly to the trailing chrUn bar.
    await chrX.focus();
    await pressTab(page);
    await tooltip.waitFor();
    await pressTab(page);
    assert.equal(await tipLink.evaluate((el) => el === document.activeElement), true);
    await pressTab(page);
    assert.equal(
      await chrUn.evaluate((el) => el === document.activeElement),
      true,
      "Tabbing past the tooltip Learn link advances focus to the following chrUn bar"
    );
    assert.match(await tooltip.innerText(), /\bchrUn\b/);

    // Focus chrY bar -> Tab to Learn link -> Enter navigates to /next/learn/sequencing#female-y-coverage.
    await chrY.focus();
    await tooltip.waitFor();
    await pressTab(page);
    assert.equal(await tipLink.evaluate((el) => el === document.activeElement), true);
    assert.equal(await tipLink.getAttribute("href"), "/next/learn/sequencing#female-y-coverage");
    await page.keyboard.press("Enter");

    await page.waitForURL(/\/next\/learn\/sequencing#female-y-coverage$/);
    const section = page.locator("#female-y-coverage");
    await section
      .getByRole("heading", { name: "Why female samples can still show reads on the Y chromosome", exact: true })
      .waitFor();
    assert.match(await section.innerText(), /PAR1 and PAR2/);
    assert.match(await section.innerText(), /non-PAR Y depth/);
    await page.waitForFunction(() => document.activeElement?.id === "female-y-coverage");
  }
);

test(
  "#2735: female residual Y depth explainer tooltip, table link, and Learn section work across all 4 locales and bare Y contig names",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const cases = [
      {
        locale: "en-US",
        personId: "claire-bare",
        yName: "Y",
        coverageHeading: "Coverage",
        tableSummary: "Chromosome coverage",
        linkLabel: "Why female samples can show Y reads",
        noteSnippet: "shared PAR/X-transposed regions",
        learnHeading: "Why female samples can still show reads on the Y chromosome",
      },
      {
        locale: "de-DE",
        personId: "claire-bare",
        yName: "Y",
        coverageHeading: "Abdeckung",
        tableSummary: "Chromosomenabdeckung",
        linkLabel: "Warum weibliche Proben Y-Reads zeigen können",
        noteSnippet: "PAR-/X-transponierte Regionen",
        learnHeading: "Warum weibliche Proben trotzdem Reads auf dem Y-Chromosom zeigen können",
      },
      {
        locale: "fr-FR",
        personId: "claire",
        yName: "chrY",
        coverageHeading: "Couverture",
        tableSummary: "Couverture par chromosome",
        linkLabel: "Pourquoi des échantillons féminins peuvent afficher des lectures Y",
        noteSnippet: "régions PAR/transposées X",
        learnHeading:
          "Pourquoi des échantillons féminins peuvent tout de même afficher des lectures sur le chromosome Y",
      },
      {
        locale: "pt-BR",
        personId: "claire-bare",
        yName: "Y",
        coverageHeading: "Cobertura",
        tableSummary: "Cobertura por cromossomo",
        linkLabel: "Por que amostras femininas podem mostrar leituras no Y",
        noteSnippet: "regiões PAR/transpostas do X",
        learnHeading: "Por que amostras femininas ainda podem mostrar leituras no cromossomo Y",
      },
    ];

    for (const item of cases) {
      const context = await browser.newContext({ viewport: { width: 1280, height: 860 }, locale: item.locale });
      try {
        const page = await context.newPage();
        await page.route("**/v1/library", (route) =>
          route.fulfill({ json: { people: fixturePeople, unassigned: [] } })
        );
        await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
        await page.goto(`${url}/next/people/${slugFor(item.personId)}`);
        const coverage = page.locator("#person-coverage");
        await coverage.locator("h2", { hasText: item.coverageHeading }).waitFor();

        // Bare "Y" or "chrY" bar tooltip shows the localized note & Learn link.
        const yBar = coverage.locator("button.depth-column").filter({ hasText: /^\s*Y\s*$/ });
        await yBar.hover();
        const tooltip = page.getByRole("tooltip");
        await tooltip.waitFor();
        const tipText = await tooltip.innerText();
        assert.ok(tipText.includes(item.yName), `${item.locale}: expected contig ${item.yName} in tooltip`);
        assert.ok(tipText.includes(item.noteSnippet), `${item.locale}: expected localized note in tooltip`);
        const tipLink = tooltip.locator("a.bar-tooltip-link");
        assert.equal((await tipLink.innerText()).trim(), item.linkLabel);
        assert.equal(await tipLink.getAttribute("href"), "/next/learn/sequencing#female-y-coverage");

        // Expandable Chromosome coverage table also shows the localized note & Learn link.
        const disclosure = coverage.locator("details").filter({ hasText: item.tableSummary });
        await disclosure.locator("summary").click();
        const tableLink = disclosure.locator('a[href="/next/learn/sequencing#female-y-coverage"]');
        await tableLink.waitFor();
        assert.equal((await tableLink.innerText()).trim(), item.linkLabel);

        // Following the link opens the localized #female-y-coverage Learn section.
        await tableLink.click();
        await page.waitForURL(/\/next\/learn\/sequencing#female-y-coverage$/);
        const section = page.locator("#female-y-coverage");
        await section.waitFor();
        assert.ok(
          (await section.innerText()).includes(item.learnHeading),
          `${item.locale}: expected localized Learn heading`
        );
      } finally {
        await context.close();
      }
    }
  }
);

test("#2907: chart note info supports touch at narrow and desktop widths", { timeout: 45_000 }, async (t) => {
  const { page, coverage } = await openCoveragePage(t, { viewport: { width: 390, height: 844 }, hasTouch: true });
  const figure = coverage.getByRole("figure");
  const info = figure.getByRole("button", { name: "Mean depth", exact: true });
  const tooltip = page.getByRole("tooltip");
  for (const width of [390, 1280]) {
    await page.setViewportSize({ width, height: 844 });
    const target = await info.boundingBox();
    assert.ok(target.width >= 44 && target.height >= 44, `Chart info target is ${target.width}×${target.height}`);
    await info.tap();
    await tooltip.waitFor();
    assert.equal(
      await tooltip.innerText(),
      "Mean depth by chromosome. Only chromosomes with depth measurements are shown."
    );
    assertInsideViewport(await tooltip.boundingBox(), { width, height: 844 }, 0, "chart note");
    await info.tap();
    await tooltip.waitFor({ state: "hidden" });
    assert.equal(await info.getAttribute("aria-expanded"), "false");
  }
});
