import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { advancePoll } from "./poll-clock.mjs";
import { startPreview } from "./preview.mjs";

const adaId = "1".repeat(32);
const emptyPersonId = "2".repeat(32);

function makeFixtureLibrary() {
  return {
    version: "storage-breakdown-fixture",
    people: [
      {
        id: adaId,
        name: "Ada Lovelace",
        files: [
          {
            id: "a".repeat(64),
            name: "ada_R1.fastq.gz",
            location: "/genomes/ada/ada_R1.fastq.gz",
            kind: "FASTQ",
            size_bytes: 38_900_000_000,
            status: "ready",
            origin: "lab",
          },
          {
            id: "b".repeat(64),
            name: "ada_R2.fastq.gz",
            location: "/genomes/ada/ada_R2.fastq.gz",
            kind: "FASTQ",
            size_bytes: 38_900_000_000,
            status: "ready",
            origin: "lab",
          },
          {
            id: "c".repeat(64),
            name: "ada.cram",
            location: "/genomes/ada/ada.cram",
            kind: "CRAM",
            size_bytes: 31_500_000_000,
            status: "ready",
            build: "GRCh38",
            origin: "generated",
          },
          {
            id: "d".repeat(64),
            name: "ada.vcf.gz",
            location: "/genomes/ada/ada.vcf.gz",
            kind: "VCF",
            size_bytes: 1_200_000_000,
            status: "ready",
            build: "GRCh38",
            origin: "generated",
          },
          {
            id: "e".repeat(64),
            name: "ada_23andme.txt",
            location: "/genomes/ada/ada_23andme.txt",
            kind: "RAW",
            size_bytes: 27_400_000,
            status: "ready",
            origin: "lab",
          },
          {
            id: "f".repeat(64),
            name: "ada.cfasta.gz",
            location: "/genomes/ada/ada.cfasta.gz",
            kind: "cFASTA",
            size_bytes: 450_000_000,
            status: "ready",
            origin: "generated",
          },
          {
            id: "9".repeat(64),
            name: "ada_cloud.cram",
            location: "/genomes/ada/ada_cloud.cram",
            kind: "CRAM",
            size_bytes: 0,
            status: "online_only",
            origin: "lab",
          },
          {
            id: "8".repeat(64),
            name: "ada_making.bam",
            location: "/genomes/ada/ada_making.bam",
            kind: "BAM",
            size_bytes: 15_000_000_000,
            status: "being_made",
            origin: "generated",
          },
        ],
      },
      {
        id: emptyPersonId,
        name: "Grace Hopper",
        files: [],
      },
    ],
    unassigned: [
      {
        id: "7".repeat(64),
        name: "unassigned.bam",
        location: "/genomes/unassigned.bam",
        kind: "BAM",
        size_bytes: 10_000_000_000,
        status: "ready",
      },
    ],
  };
}

async function setupRoutes(page, libraryPayload) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "storage-fixture";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route(/\/v1\/library(?:\?|$)/, (route) => route.fulfill({ json: libraryPayload }));
  await page.route("**/v1/disks", (route) =>
    route.fulfill({ json: { disks: [{ id: "main", name: "/genomes", free_bytes: 500_000_000_000 }] } })
  );
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/ops*", (route) => route.fulfill({ json: { ops: [] } }));
}

test(
  "#2741: mini storage breakdown renders accurately on Library and Person pages with zero overflow at desktop and 360px mobile",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const libraryPayload = makeFixtureLibrary();

    for (const [label, viewport] of [
      ["desktop 1440×900", { width: 1440, height: 900 }],
      ["mobile 360×780", { width: 360, height: 780 }],
    ]) {
      await t.test(label, async () => {
        const page = await browser.newPage({ viewport, colorScheme: "light", locale: "en-US" });
        page.setDefaultTimeout(15_000);
        try {
          await setupRoutes(page, libraryPayload);

          // 1. Library page: aggregates Ada's local files + unassigned BAM, excludes being_made, notes online-only
          await page.goto(`${url}/next/`);
          const libraryBreakdown = page.getByRole("region", { name: "Storage by file type" });
          await libraryBreakdown.waitFor();

          const libraryText = await libraryBreakdown.textContent();
          assert.match(libraryText ?? "", /FASTQ\s*2 · 77\.8 GB/);
          assert.match(libraryText ?? "", /CRAM \/ BAM\s*2 · 41\.5 GB/);
          assert.match(libraryText ?? "", /VCF \/ gVCF\s*1 · 1\.2 GB/);
          assert.match(libraryText ?? "", /cFASTA\s*1 · 450 MB/);
          assert.match(libraryText ?? "", /Microarray\s*1 · 27\.4 MB/);
          assert.match(libraryText ?? "", /Total 121 GB/);
          assert.match(libraryText ?? "", /1 online-only/);

          // #2907 B2: total appears only in the legend; disk-specific free space stays below.
          const diskSummary = page.getByRole("list", { name: "Disk space" });
          await diskSummary.waitFor();
          const diskText = await diskSummary.textContent();
          assert.equal(diskText?.trim(), "500 GB free on genomes · Job disk estimate unavailable");
          assert.equal(await page.getByText("Total 121 GB", { exact: true }).count(), 1); // locator-guard: dynamic — fixture storage total
          assert.equal(await page.getByText("121 GB of genome files", { exact: true }).count(), 0); // locator-guard: dynamic — removed fixture storage total

          // Segments use solid fills (never gradients)
          const segmentStyles = await libraryBreakdown.locator(".storage-segment").evaluateAll((elements) =>
            elements.map((el) => {
              const style = globalThis.getComputedStyle(el);
              return { backgroundImage: style.backgroundImage, backgroundColor: style.backgroundColor };
            })
          );
          assert.equal(segmentStyles.length, 5);
          for (const style of segmentStyles) {
            assert.equal(style.backgroundImage, "none", "Storage bar segments must use solid fills, never gradients");
            assert.notEqual(style.backgroundColor, "rgba(0, 0, 0, 0)");
          }

          await assertMainFits(page);

          // 2. Person page (Ada): shows Ada's breakdown inside Files section and reacts to Hide generated files
          await page.goto(`${url}/next/people/${slugFor(adaId)}`);
          const personBreakdown = page.getByRole("region", { name: "Storage by file type" });
          await personBreakdown.waitFor();

          const personText = await personBreakdown.textContent();
          assert.match(personText ?? "", /FASTQ\s*2 · 77\.8 GB/);
          assert.match(personText ?? "", /CRAM \/ BAM\s*1 · 31\.5 GB/);
          assert.match(personText ?? "", /VCF \/ gVCF\s*1 · 1\.2 GB/);
          assert.match(personText ?? "", /cFASTA\s*1 · 450 MB/);
          assert.match(personText ?? "", /Microarray\s*1 · 27\.4 MB/);
          assert.match(personText ?? "", /Total 111 GB/);
          assert.match(personText ?? "", /1 online-only/);

          // Positioned right below Files heading and above the file list
          const filesHeading = page.getByRole("heading", { name: "Files", exact: true });
          const headingBox = await filesHeading.boundingBox();
          const breakdownBox = await personBreakdown.boundingBox();
          assert.ok(headingBox && breakdownBox && breakdownBox.y >= headingBox.y, "Breakdown sits under Files heading");

          await assertMainFits(page);

          // Toggle "Hide generated files" -> generated CRAM, VCF, cFASTA are hidden; lab FASTQ + Microarray remain
          const hideGenerated = page.getByRole("checkbox", { name: /Hide generated files/ });
          await hideGenerated.check();
          await page.waitForFunction(
            () => {
              const region = document.querySelector('section[aria-label="Storage by file type"]');
              return region?.textContent?.includes("Total 77.8 GB") ?? false;
            },
            undefined,
            { timeout: 5_000 }
          );
          const labOnlyText = await personBreakdown.textContent();
          assert.doesNotMatch(labOnlyText ?? "", /CRAM \/ BAM/);
          assert.match(labOnlyText ?? "", /FASTQ\s*2 · 77\.8 GB/);
          assert.match(labOnlyText ?? "", /Microarray\s*1 · 27\.4 MB/);
          await assertMainFits(page);

          // 3. Empty person page (Grace): breakdown is gracefully omitted
          await page.goto(`${url}/next/people/${slugFor(emptyPersonId)}`);
          await page.getByRole("heading", { name: "Grace Hopper", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
          assert.equal(await page.getByRole("region", { name: "Storage by file type" }).count(), 0);
          await assertMainFits(page);
        } finally {
          await page.close();
        }
      });
    }
  }
);

test("#2907 B2: stale disk information needs files or disk details", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const emptyLibrary = { version: "empty-storage-fixture", people: [], unassigned: [] };
  for (const [label, library, disks, expectedNotes] of [
    ["empty Library", emptyLibrary, [], 0],
    ["files without disks", makeFixtureLibrary(), [], 1],
    ["disk details without files", emptyLibrary, [{ id: "main", name: "/genomes", free_bytes: 500_000_000_000 }], 1],
  ]) {
    await t.test(label, async () => {
      const page = await browser.newPage();
      try {
        await page.clock.install();
        await setupRoutes(page, library);
        let diskReads = 0;
        await page.route("**/v1/disks", (route) => {
          diskReads++;
          return diskReads === 1
            ? route.fulfill({ json: { disks } })
            : route.fulfill({ status: 500, json: { error: { code: "internal" } } });
        });
        const diskUrl = `${url}/v1/disks`;
        const [initial] = await Promise.all([page.waitForResponse(diskUrl), page.goto(`${url}/next/`)]);
        assert.equal(initial.status(), 200);
        await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
        // The second poll starts only after the first failed refresh has settled in the UI.
        for (let poll = 0; poll < 2; poll++) {
          const [response] = await Promise.all([
            page.waitForResponse(diskUrl),
            advancePoll(page, () => diskReads, diskUrl, 5_000),
          ]);
          assert.equal(response.status(), 500);
        }
        assert.equal(
          await page.getByText("Disk information may be out of date.", { exact: true }).count(),
          expectedNotes
        );
      } finally {
        await page.close();
      }
    });
  }
});

function parseCssRgba(colorStr) {
  const srgb = colorStr.match(/^color\(srgb\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)(?:\s*\/\s*([0-9.]+))?\)/i);
  if (srgb) {
    return [
      Number(srgb[1]) * 255,
      Number(srgb[2]) * 255,
      Number(srgb[3]) * 255,
      srgb[4] === undefined ? 1 : Number(srgb[4]),
    ];
  }
  const rgb = colorStr.match(/^rgba?\(\s*([0-9.]+)[,\s]+([0-9.]+)[,\s]+([0-9.]+)(?:[,\s/]+([0-9.]+))?\s*\)/i);
  if (rgb) {
    return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3]), rgb[4] === undefined ? 1 : Number(rgb[4])];
  }
  throw new Error(`Unsupported CSS color format: ${colorStr}`);
}

function compositeOver(fg, bg) {
  const alpha = fg[3];
  const outAlpha = alpha + bg[3] * (1 - alpha);
  if (outAlpha === 0) return [0, 0, 0, 0];
  return [
    (fg[0] * alpha + bg[0] * bg[3] * (1 - alpha)) / outAlpha,
    (fg[1] * alpha + bg[1] * bg[3] * (1 - alpha)) / outAlpha,
    (fg[2] * alpha + bg[2] * bg[3] * (1 - alpha)) / outAlpha,
    outAlpha,
  ];
}

function effectiveBackground(layerStrings, fallbackBg) {
  let acc = parseCssRgba(fallbackBg);
  for (const layer of layerStrings) {
    const rgba = parseCssRgba(layer);
    if (rgba[3] > 0) acc = compositeOver(rgba, acc);
  }
  return acc;
}

function relativeLuminance([r, g, b]) {
  const lin = (channel) => {
    const s = channel / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

function contrastRatioRgb(fgRgb, bgRgb) {
  const l1 = relativeLuminance(fgRgb);
  const l2 = relativeLuminance(bgRgb);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

test(
  "file-type tag pills in FileRow carry semantic data-category attributes and distinct WCAG AA tinted colors in light and dark themes",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const libraryPayload = makeFixtureLibrary();
    // Extend Ada's files with gVCF, BCF, and an "other" (unknown/BED) format so every
    // rendered category — including online-only CRAM and transparent-bg "other" — is tested.
    libraryPayload.people[0].files.push(
      {
        id: "6".repeat(64),
        name: "ada.g.vcf.gz",
        location: "/genomes/ada/ada.g.vcf.gz",
        kind: "gVCF",
        size_bytes: 500_000_000,
        status: "ready",
        build: "GRCh38",
        origin: "generated",
      },
      {
        id: "5".repeat(64),
        name: "ada.bcf",
        location: "/genomes/ada/ada.bcf",
        kind: "BCF",
        size_bytes: 300_000_000,
        status: "ready",
        build: "GRCh38",
        origin: "generated",
      },
      {
        id: "4".repeat(64),
        name: "ada_targets.bed",
        location: "/genomes/ada/ada_targets.bed",
        kind: "BED",
        size_bytes: 120_000,
        status: "ready",
        origin: "lab",
      }
    );

    for (const theme of ["light", "dark"]) {
      await t.test(`${theme} theme`, async () => {
        const page = await browser.newPage({
          viewport: { width: 1280, height: 800 },
          colorScheme: theme,
          locale: "en-US",
        });
        page.setDefaultTimeout(15_000);
        try {
          await setupRoutes(page, libraryPayload);
          await page.addInitScript((activeTheme) => {
            document.documentElement.dataset.theme = activeTheme;
          }, theme);
          await page.goto(`${url}/next/people/${slugFor(adaId)}`);
          await page.getByRole("heading", { name: "Files", exact: true }).waitFor();
          await page.evaluate((activeTheme) => {
            document.documentElement.dataset.theme = activeTheme;
          }, theme);

          // StorageBreakdown cFASTA swatch uses the shared neutral token (--c-text-2), not amber (--v2-s4).
          const cfastaSwatchCheck = await page.evaluate(() => {
            const rootStyle = globalThis.getComputedStyle(document.documentElement);
            const items = [...document.querySelectorAll(".storage-legend .storage-item")];
            const cfastaItem = items.find((item) => item.textContent?.includes("cFASTA"));
            const swatch = cfastaItem?.querySelector(".storage-swatch");
            const probe = document.createElement("span");
            probe.style.color = "var(--c-text-2)";
            probe.style.backgroundColor = "var(--v2-s4)";
            document.body.append(probe);
            const probeStyle = globalThis.getComputedStyle(probe);
            const expectedNeutral = probeStyle.color;
            const forbiddenAmber = probeStyle.backgroundColor;
            probe.remove();
            return {
              swatchBg: swatch ? globalThis.getComputedStyle(swatch).backgroundColor : null,
              expectedNeutral,
              forbiddenAmber,
              themeAttr: document.documentElement.dataset.theme,
              rootSurface: rootStyle.getPropertyValue("--c-surface").trim(),
            };
          });
          assert.equal(
            cfastaSwatchCheck.swatchBg,
            cfastaSwatchCheck.expectedNeutral,
            `${theme}: cFASTA swatch must use neutral --c-text-2`
          );
          assert.notEqual(
            cfastaSwatchCheck.swatchBg,
            cfastaSwatchCheck.forbiddenAmber,
            `${theme}: cFASTA swatch must not use amber --v2-s4`
          );

          const expectedByFile = new Map([
            ["ada.cram", "alignment"],
            ["ada_cloud.cram", "alignment"],
            ["ada_making.bam", "alignment"],
            ["ada_R1/R2.fastq.gz", "fastq"],
            ["ada.vcf.gz", "variant"],
            ["ada.g.vcf.gz", "variant"],
            ["ada.bcf", "variant"],
            ["ada_23andme.txt", "microarray"],
            ["ada.cfasta.gz", "cfasta"],
            ["ada_targets.bed", "other"],
          ]);

          // Collect EVERY rendered file-type pill on the page (including online-only CRAM,
          // gVCF, BCF, and "other") along with ancestor background layers for alpha compositing.
          const renderedPills = await page.locator(".source-files > li").evaluateAll((rows) =>
            rows.map((row) => {
              const filename = row.querySelector("bdi.filename")?.textContent?.trim() ?? "";
              const tag = row.querySelector(".file-badges > .tag");
              const s = tag ? globalThis.getComputedStyle(tag) : null;
              const layers = [];
              for (let node = tag; node; node = node.parentElement) {
                layers.unshift(globalThis.getComputedStyle(node).backgroundColor);
              }
              return {
                filename,
                category: tag?.getAttribute("data-category") ?? null,
                backgroundColor: s?.backgroundColor ?? "",
                backgroundImage: s?.backgroundImage ?? "",
                color: s?.color ?? "",
                borderColor: s?.borderColor ?? "",
                bgLayers: layers,
              };
            })
          );

          assert.equal(
            renderedPills.length,
            expectedByFile.size,
            `${theme}: expected all ${expectedByFile.size} rendered file rows`
          );

          const fallbackBg = theme === "dark" ? "rgb(11, 16, 32)" : "rgb(246, 245, 241)";
          const tintedStyles = new Map();
          const seenCategories = new Set();

          for (const pill of renderedPills) {
            const expectedCategory = expectedByFile.get(pill.filename);
            assert.ok(expectedCategory, `${theme}: unexpected rendered file ${pill.filename}`);
            assert.equal(pill.category, expectedCategory, `${theme}: ${pill.filename} tag category`);
            assert.equal(pill.backgroundImage, "none", `${theme}: ${pill.filename} tag must not use gradients`);

            const effBg = effectiveBackground(pill.bgLayers, fallbackBg);
            const fgRgb = compositeOver(parseCssRgba(pill.color), effBg);
            const ratio = contrastRatioRgb(fgRgb, effBg);
            assert.ok(
              ratio >= 4.5,
              `${theme} ${pill.filename} (${pill.category}) tag contrast ${ratio.toFixed(2)}:1 below WCAG AA 4.5:1 (fg=${pill.color}, bg=${pill.backgroundColor})`
            );

            seenCategories.add(pill.category);
            if (pill.category !== "other") {
              assert.notEqual(
                pill.backgroundColor,
                "rgba(0, 0, 0, 0)",
                `${theme}: ${pill.filename} (${pill.category}) tag must have tinted fill`
              );
              tintedStyles.set(pill.category, pill);
            }
          }

          assert.deepEqual(
            [...seenCategories].sort(),
            ["alignment", "cfasta", "fastq", "microarray", "other", "variant"],
            `${theme}: all 6 file-type categories must be tested`
          );

          // Distinct visual colors across the 5 tinted categories (alignment, fastq, variant, microarray, cfasta).
          const distinctBgs = new Set([...tintedStyles.values()].map((s) => s.backgroundColor));
          const distinctText = new Set([...tintedStyles.values()].map((s) => s.color));
          assert.equal(distinctBgs.size, 5, `${theme}: expected 5 distinct tinted category tag backgrounds`);
          assert.equal(distinctText.size, 5, `${theme}: expected 5 distinct tinted category tag text colors`);

          // CRAM uses a TermLink inside the tag and must inherit the alignment pill color.
          const cramRow = page.locator(".source-files > li").filter({
            has: page.locator("bdi.filename", { hasText: "ada.cram" }),
          });
          const cramColors = await cramRow
            .locator(".file-badges > .tag")
            .first()
            .evaluate((tagEl) => {
              const link = tagEl.querySelector(".term-link");
              return {
                tagColor: globalThis.getComputedStyle(tagEl).color,
                linkColor: link ? globalThis.getComputedStyle(link).color : null,
              };
            });
          assert.equal(
            cramColors.linkColor,
            cramColors.tagColor,
            `${theme}: CRAM TermLink inherits alignment tag color`
          );
        } finally {
          await page.close();
        }
      });
    }
  }
);
