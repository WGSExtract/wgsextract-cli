import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const alexId = "a".repeat(32);
const alexFileId = "1".repeat(64);
const alexCramPath = "/fixture/alex/alex_30x.cram";

const claraId = "c".repeat(32);
const claraFileId = "2".repeat(64);
const claraCramPath = "/fixture/clara/clara_30x.cram";

const toniId = "e".repeat(32);
const toniKitId = "3".repeat(64);
const toniKitPath = "/fixture/toni/23andme_v5.zip";

const maleEvidence = { value: "Male", method: "chrX/chrY depth", confidence: "high", declared: false };
const femaleEvidence = { value: "Female", method: "chrX/chrY depth", confidence: "high", declared: false };

const sampleCoverage = {
  job_id: "cov-job-1",
  scope: "whole_file",
  sampled: false,
  mean_depth: 31.4,
  mapped_pct: 99.1,
  chromosomes: [
    { name: "chr1", depth: 31.2 },
    { name: "chr2", depth: 31.5 },
    { name: "chrX", depth: 15.6 },
    { name: "chrY", depth: 15.1 },
  ],
};

function savedJobsFor(source) {
  if (source === alexCramPath) {
    return [
      {
        id: "alex-y-1",
        op: "lineage/y",
        status: "succeeded",
        created: "2026-04-01T10:00:00Z",
        finished: "2026-04-01T10:00:00Z",
        result: {
          metrics: { haplogroup: "R-M269", haplogroup_marker: "M269", qc_score: 0.99 },
          details: { tree: { name: "YFull", version: "12.0" } },
        },
      },
      {
        id: "alex-mt-1",
        op: "lineage/mt",
        status: "succeeded",
        created: "2026-04-01T10:01:00Z",
        finished: "2026-04-01T10:01:00Z",
        result: {
          metrics: { haplogroup: "H1a1", haplogroup_quality: 0.99 },
        },
      },
      {
        id: "alex-admix-1",
        op: "ancestry/admixture",
        status: "succeeded",
        created: "2026-04-01T10:02:00Z",
        finished: "2026-04-01T10:02:00Z",
        result: {
          metrics: {
            ancestry_k7_european: 0.54,
            ancestry_k7_middle_eastern: 0.28,
            ancestry_k7_central_and_south_asian: 0.13,
            ancestry_k7_indigenous_american: 0.05,
          },
        },
      },
    ];
  }
  if (source === claraCramPath) {
    return [
      {
        id: "clara-mt-1",
        op: "lineage/mt",
        status: "succeeded",
        created: "2026-04-01T10:01:00Z",
        finished: "2026-04-01T10:01:00Z",
        result: {
          metrics: { haplogroup: "K1a1b1a", haplogroup_quality: 0.98 },
        },
      },
      {
        id: "clara-admix-1",
        op: "ancestry/admixture",
        status: "succeeded",
        created: "2026-04-01T10:02:00Z",
        finished: "2026-04-01T10:02:00Z",
        result: {
          metrics: {
            ancestry_k7_european: 0.62,
            ancestry_k7_middle_eastern: 0.24,
            ancestry_k7_central_and_south_asian: 0.1,
            ancestry_k7_east_asian: 0.04,
          },
        },
      },
    ];
  }
  if (source === toniKitPath) {
    return [
      {
        id: "toni-chip-1",
        op: "microarray/identify",
        status: "succeeded",
        created: "2026-04-01T10:05:00Z",
        finished: "2026-04-01T10:05:00Z",
        result: {
          metrics: {
            probes: 638529,
            nocalls: 6100,
            build: "GRCh37",
            inferred_sex: "Female",
            revision: "23andme_v5",
          },
          details: {
            vendor_version: "23andMe v5",
            totals: { num_probes: 638529, nocalls: 6100, heterozygous_pct: 29.1 },
          },
          outputs: [{ path: "/fixture/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" }],
        },
      },
    ];
  }
  return [];
}

let sharedUrl;
let sharedBrowser;

async function withControlledPage(
  t,
  { viewport = { width: 1440, height: 900 }, isMobile = false, hasTouch = false, savedMode = "populated" },
  fn
) {
  const context = await sharedBrowser.newContext({ viewport, isMobile, hasTouch });
  const page = await context.newPage();
  page.setDefaultTimeout(15_000);
  const gate = Promise.withResolvers();
  let savedRequested = 0;
  const allSaved =
    savedMode === "populated"
      ? [...savedJobsFor(alexCramPath), ...savedJobsFor(claraCramPath), ...savedJobsFor(toniKitPath)]
      : [];
  const jobsById = new Map(allSaved.map((job) => [job.id, job]));

  t.after(async () => {
    gate.resolve();
    if (!page.isClosed()) await page.close().catch(() => undefined);
    await context.close().catch(() => undefined);
  });

  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-person-loading-stability";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        remote: false,
        network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
        values: { keep_awake: false },
      },
    })
  );
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        version: "v1",
        people: [
          {
            id: alexId,
            name: "Alex Mercer",
            sex_evidence: maleEvidence,
            files: [
              {
                id: alexFileId,
                name: "alex_30x.cram",
                location: alexCramPath,
                kind: "CRAM",
                size_bytes: 18_500_000_000,
                status: "ready",
                build: "GRCh38",
                depth: 31.4,
                sex_evidence: maleEvidence,
                observed_sex: maleEvidence,
                y_sex_evidence: maleEvidence,
                coverage: sampleCoverage,
              },
            ],
          },
          {
            id: claraId,
            name: "Clara Vance",
            sex_evidence: femaleEvidence,
            files: [
              {
                id: claraFileId,
                name: "clara_30x.cram",
                location: claraCramPath,
                kind: "CRAM",
                size_bytes: 17_200_000_000,
                status: "ready",
                build: "GRCh38",
                depth: 31.4,
                sex_evidence: femaleEvidence,
                observed_sex: femaleEvidence,
                y_sex_evidence: femaleEvidence,
                coverage: sampleCoverage,
              },
            ],
          },
          {
            id: toniId,
            name: "Toni Kit",
            files: [
              {
                id: toniKitId,
                name: "23andme_v5.zip",
                location: toniKitPath,
                kind: "RAW",
                size_bytes: 18_000_000,
                status: "ready",
                build: "GRCh37",
              },
            ],
          },
        ],
        unassigned: [],
        unlisted: [],
      },
    })
  );
  await page.route("**/api/next/jobs?*", (route) =>
    route.fulfill({
      json: {
        jobs:
          savedMode === "populated"
            ? [
                ...savedJobsFor(alexCramPath).map(({ id, op, status, created, finished }) => ({
                  id,
                  op,
                  status,
                  created,
                  finished,
                  inputs: { paths: [alexCramPath] },
                })),
                ...savedJobsFor(claraCramPath).map(({ id, op, status, created, finished }) => ({
                  id,
                  op,
                  status,
                  created,
                  finished,
                  inputs: { paths: [claraCramPath] },
                })),
                ...savedJobsFor(toniKitPath).map(({ id, op, status, created, finished }) => ({
                  id,
                  op,
                  status,
                  created,
                  finished,
                  inputs: { paths: [toniKitPath] },
                })),
              ]
            : [],
      },
    })
  );
  await page.route("**/v1/jobs?source=*", async (route) => {
    savedRequested += 1;
    await gate.promise;
    if (savedMode === "unavailable") {
      await route.fulfill({ status: 500, json: { error: "unavailable" } });
      return;
    }
    const source = new URL(route.request().url()).searchParams.get("source");
    const list =
      savedMode === "populated"
        ? savedJobsFor(source).map(({ id, op, status, finished }) => ({ id, op, status, finished }))
        : [];
    await route.fulfill({ json: { jobs: list } });
  });
  await page.route(/\/(?:v1|api\/next)\/jobs\/(?!events$)[^/?]+$/, (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-1);
    const job = jobsById.get(id);
    if (!job) return route.fulfill({ status: 404, json: { error: "not_found" } });
    return route.fulfill({ json: job });
  });

  await fn(page, {
    releaseSavedResults: () => gate.resolve(),
    savedRequests: () => savedRequested,
  });
}

async function measurePersonCards(page) {
  return page.evaluate(() => {
    const lineage = document.querySelector("dl.lineage");
    const ancestry = document.querySelector(".ancestry-body");
    const ancestryHeading = document.querySelector(".ancestry-heading");
    const coverage = document.querySelector("#person-coverage");
    const rect = (el) => {
      if (!el) return null;
      const box = el.getBoundingClientRect();
      return { y: Math.round(box.y * 10) / 10, height: Math.round(box.height * 10) / 10 };
    };
    const lineageColumns = [...document.querySelectorAll("dl.lineage > div")].map(
      (el) => Math.round(el.getBoundingClientRect().width * 10) / 10
    );
    return {
      lineage: rect(lineage),
      ancestry: rect(ancestry),
      ancestryHeading: rect(ancestryHeading),
      coverage: rect(coverage),
      lineageColumns,
      lineageBusy: lineage?.getAttribute("aria-busy") ?? null,
      ancestryBusy: ancestry?.getAttribute("aria-busy") ?? null,
    };
  });
}

describe("Person page loading stability", () => {
  const cleanups = [];
  const suiteAbort = new AbortController();
  const scope = {
    signal: suiteAbort.signal,
    after(fn) {
      cleanups.push(fn);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const starts = [startPreview(scope), launchBrowser(scope)];
      try {
        [sharedUrl, sharedBrowser] = await Promise.all(starts);
      } catch (error) {
        suiteAbort.abort();
        await Promise.allSettled(starts);
        throw error;
      }
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    suiteAbort.abort();
    const results = await Promise.allSettled(
      cleanups
        .splice(0)
        .reverse()
        .map((fn) => fn())
    );
    const failed = results.find((result) => result.status === "rejected");
    if (failed) throw failed.reason;
  });

  for (const wideFont of [false, true]) {
    test(`desktop${wideFont ? " with wider font" : ""}: Lineage and Ancestral Roots hold their loaded height while saved results load`, async (t) => {
      await withControlledPage(t, { viewport: { width: 1440, height: 900 } }, async (page, { releaseSavedResults }) => {
        await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
        if (wideFont) {
          // Stress label widths independently of the platform's monospace fallback.
          await page.addStyleTag({ content: ".ancestry-body { font-family: monospace; letter-spacing: 1px; }" });
        }
        const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await region.getByText("Looking for saved results…").first().waitFor();

        const during = await measurePersonCards(page);
        assert.ok(
          during.lineage && during.ancestry && during.coverage,
          "Expected Lineage, Ancestral Roots, and Coverage"
        );
        assert.equal(during.lineageBusy, "true", "Expected Lineage card to set aria-busy while loading");
        assert.equal(during.ancestryBusy, "true", "Expected Ancestral Roots card to set aria-busy while loading");

        // Verify zero gradients on skeleton placeholders.
        const skeletonGradients = await page.evaluate(
          () =>
            [...document.querySelectorAll("[class*='skeleton']")].filter((el) =>
              globalThis.getComputedStyle(el).backgroundImage.includes("gradient")
            ).length
        );
        assert.equal(skeletonGradients, 0, "Skeleton elements must use solid flat fills with zero gradients");

        await assertMainFits(page);

        releaseSavedResults();
        await region.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
        await region.getByText("H1a1", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
        await region.getByRole("list", { name: "Largest reported components", exact: true }).waitFor();

        const afterLoad = await measurePersonCards(page);
        assert.equal(afterLoad.lineageBusy, null, "Expected Lineage aria-busy cleared after load");
        assert.equal(afterLoad.ancestryBusy, null, "Expected Ancestral Roots aria-busy cleared after load");
        // #2907 ann-9aeca16a: the loaded tooltip target must not grow the heading.
        assert.equal(afterLoad.ancestryHeading.height, during.ancestryHeading.height);

        const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
        const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
        const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

        assert.ok(
          lineageShift <= 4,
          `Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> loaded=${afterLoad.lineage.height}px)`
        );
        assert.ok(
          ancestryShift <= 4,
          `Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> loaded=${afterLoad.ancestry.height}px)`
        );
        assert.ok(
          coverageYShift <= 6,
          `Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> loaded=${afterLoad.coverage.y}px)`
        );
        if (wideFont) {
          const legend = region.getByRole("list", { name: "Largest reported components", exact: true });
          const items = await legend.locator("li").evaluateAll((elements) =>
            elements.map((element) => {
              const label = element.querySelector("span");
              const value = element.querySelector("strong");
              const box = element.getBoundingClientRect();
              const valueBox = value.getBoundingClientRect();
              return {
                y: box.y,
                labelTruncated: label.scrollWidth > label.clientWidth,
                labelAvailable: label.title === label.textContent,
                valueFits: valueBox.x >= box.x && valueBox.right <= box.right,
              };
            })
          );
          assert.equal(new Set(items.map(({ y }) => y)).size, 1, "Expected one desktop legend row");
          assert.ok(
            items.some(({ labelTruncated }) => labelTruncated),
            "Wider font must exercise label truncation"
          );
          assert.ok(
            items.every(({ labelAvailable }) => labelAvailable),
            "Full labels must remain available"
          );
          assert.ok(
            items.every(({ valueFits }) => valueFits),
            "Percentages must remain visible"
          );
        }
        await assertMainFits(page);
      });
    });
  }

  test("desktop empty results: Lineage and Ancestral Roots preserve height when saved results resolve empty", async (t) => {
    await withControlledPage(
      t,
      { viewport: { width: 1440, height: 900 }, savedMode: "empty" },
      async (page, { releaseSavedResults }) => {
        await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
        const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await region.getByText("Looking for saved results…").first().waitFor();

        const during = await measurePersonCards(page);
        assert.equal(during.lineageBusy, "true", "Expected Lineage card to set aria-busy while loading");
        assert.equal(during.ancestryBusy, "true", "Expected Ancestral Roots card to set aria-busy while loading");

        releaseSavedResults();
        await region.getByText("No saved ancestry result.", { exact: true }).waitFor();
        await region.getByText("No saved result.").first().waitFor();

        const afterLoad = await measurePersonCards(page);
        assert.equal(afterLoad.lineageBusy, null, "Expected Lineage aria-busy cleared after empty load");
        assert.equal(afterLoad.ancestryBusy, null, "Expected Ancestral Roots aria-busy cleared after empty load");

        const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
        const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
        const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

        assert.ok(
          lineageShift <= 4,
          `Empty Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> empty=${afterLoad.lineage.height}px)`
        );
        assert.ok(
          ancestryShift <= 4,
          `Empty Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> empty=${afterLoad.ancestry.height}px)`
        );
        assert.ok(
          coverageYShift <= 6,
          `Empty Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> empty=${afterLoad.coverage.y}px)`
        );
        await assertMainFits(page);
      }
    );
  });

  test("desktop unavailable results: Lineage and Ancestral Roots preserve height on error", async (t) => {
    await withControlledPage(
      t,
      { viewport: { width: 1440, height: 900 }, savedMode: "unavailable" },
      async (page, { releaseSavedResults }) => {
        await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
        const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await region.getByText("Looking for saved results…").first().waitFor();

        const during = await measurePersonCards(page);

        releaseSavedResults();
        await region.getByText("No result confirmed.", { exact: true }).first().waitFor();
        await region.getByRole("button", { name: "Check saved results again", exact: true }).waitFor();

        const afterLoad = await measurePersonCards(page);
        const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
        const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
        const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

        assert.ok(
          lineageShift <= 4,
          `Unavailable Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> error=${afterLoad.lineage.height}px)`
        );
        assert.ok(
          ancestryShift <= 4,
          `Unavailable Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> error=${afterLoad.ancestry.height}px)`
        );
        assert.ok(
          coverageYShift <= 6,
          `Unavailable Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> error=${afterLoad.coverage.y}px)`
        );
        await assertMainFits(page);
      }
    );
  });

  test("narrow two-column viewport: Lineage reserves 3 wrapped external links with near-zero shift", async (t) => {
    await withControlledPage(
      t,
      { viewport: { width: 500, height: 900 }, isMobile: true, hasTouch: true },
      async (page, { releaseSavedResults }) => {
        await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
        const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await region.getByText("Looking for saved results…").first().waitFor();

        const during = await measurePersonCards(page);
        assert.equal(during.lineageColumns.length, 2, "Expected two-column Lineage layout at 500px viewport");
        for (const colWidth of during.lineageColumns) {
          assert.ok(
            colWidth >= 200 && colWidth <= 230,
            `Expected narrow Lineage column width in 200-230px range, got ${colWidth}px`
          );
        }

        const pillMetrics = await page.evaluate(() => {
          const group = document.querySelector("dl.lineage .skeleton-pills");
          const pills = [...(group?.querySelectorAll(".skeleton-pill") ?? [])];
          return pills.map((el) => {
            const box = el.getBoundingClientRect();
            return { y: Math.round(box.y), height: Math.round(box.height) };
          });
        });
        assert.equal(pillMetrics.length, 3, "Expected 3 external-link skeleton pills matching YFull, HRAS, and FTDNA");
        assert.equal(
          new Set(pillMetrics.map((p) => p.y)).size,
          2,
          "Expected 3 skeleton pills to wrap onto 2 rows at narrow 200-230px column width"
        );
        for (const pill of pillMetrics) {
          assert.ok(pill.height >= 44, `Expected touch-sized skeleton pill >= 44px, got ${pill.height}px`);
        }

        await assertMainFits(page);

        releaseSavedResults();
        await region.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
        await region.getByText("H1a1", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
        await region.getByRole("list", { name: "Largest reported components", exact: true }).waitFor();

        const afterLoad = await measurePersonCards(page);
        const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
        const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
        const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

        assert.ok(
          lineageShift <= 4,
          `Narrow two-column Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> loaded=${afterLoad.lineage.height}px)`
        );
        assert.ok(
          ancestryShift <= 4,
          `Narrow two-column Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> loaded=${afterLoad.ancestry.height}px)`
        );
        assert.ok(
          coverageYShift <= 6,
          `Narrow two-column Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> loaded=${afterLoad.coverage.y}px)`
        );
        await assertMainFits(page);
      }
    );
  });

  for (const [label, width, mode] of [
    ["narrow two-column", 500, "empty"],
    ["narrow two-column", 500, "unavailable"],
    ["fractional 567px two-column", 567, "empty"],
  ]) {
    test(`${label} ${mode} results: Lineage and Ancestral Roots preserve wrapped height`, async (t) => {
      await withControlledPage(
        t,
        { viewport: { width, height: 900 }, isMobile: true, hasTouch: true, savedMode: mode },
        async (page, { releaseSavedResults }) => {
          await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
          const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
          await region.getByText("Looking for saved results…").first().waitFor();

          const during = await measurePersonCards(page);
          assert.equal(during.lineageColumns.length, 2, "Expected two-column Lineage layout at 500px viewport");

          releaseSavedResults();
          if (mode === "empty") {
            await region.getByText("No saved ancestry result.", { exact: true }).waitFor();
            await region.getByText("No saved result.").first().waitFor();
          } else {
            await region.getByText("No result confirmed.", { exact: true }).first().waitFor();
            await region.getByRole("button", { name: "Check saved results again", exact: true }).waitFor();
          }

          const afterLoad = await measurePersonCards(page);
          const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
          const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
          const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

          assert.ok(
            lineageShift <= 4,
            `Narrow ${mode} Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> ${mode}=${afterLoad.lineage.height}px)`
          );
          assert.ok(
            ancestryShift <= 4,
            `Narrow ${mode} Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> ${mode}=${afterLoad.ancestry.height}px)`
          );
          assert.ok(
            coverageYShift <= 6,
            `Narrow ${mode} Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> ${mode}=${afterLoad.coverage.y}px)`
          );
          await assertMainFits(page);
        }
      );
    });
  }

  test("mobile touch viewport: Lineage and Ancestral Roots avoid large vertical jump while loading", async (t) => {
    await withControlledPage(
      t,
      { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true },
      async (page, { releaseSavedResults }) => {
        await page.goto(`${sharedUrl}/next/people/${slugFor(alexId)}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Alex Mercer" }).waitFor(); // locator-guard: dynamic — fixture person name
        const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await region.getByText("Looking for saved results…").first().waitFor();

        const during = await measurePersonCards(page);
        await assertMainFits(page);

        releaseSavedResults();
        await region.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
        await region.getByRole("list", { name: "Largest reported components", exact: true }).waitFor();

        const afterLoad = await measurePersonCards(page);
        const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
        const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
        const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

        assert.ok(
          lineageShift <= 12,
          `Mobile Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> loaded=${afterLoad.lineage.height}px)`
        );
        assert.ok(
          ancestryShift <= 28,
          `Mobile Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> loaded=${afterLoad.ancestry.height}px)`
        );
        assert.ok(
          coverageYShift <= 28,
          `Mobile Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> loaded=${afterLoad.coverage.y}px)`
        );
        await assertMainFits(page);
      }
    );
  });

  test("female sample: Y-DNA shows not applicable immediately while mtDNA and Ancestral Roots hold loaded height", async (t) => {
    await withControlledPage(t, { viewport: { width: 1440, height: 900 } }, async (page, { releaseSavedResults }) => {
      await page.goto(`${sharedUrl}/next/people/${slugFor(claraId)}`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Clara Vance" }).waitFor(); // locator-guard: dynamic — fixture person name
      const region = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
      await region.getByText("Not applicable for female samples — Y-DNA requires a Y chromosome.").waitFor();
      await region.getByText("Looking for saved results…").first().waitFor();

      const during = await measurePersonCards(page);

      releaseSavedResults();
      await region.getByText("K1a1b1a", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
      await region.getByRole("list", { name: "Largest reported components", exact: true }).waitFor();

      const afterLoad = await measurePersonCards(page);
      const lineageShift = Math.abs(afterLoad.lineage.height - during.lineage.height);
      const ancestryShift = Math.abs(afterLoad.ancestry.height - during.ancestry.height);
      const coverageYShift = Math.abs(afterLoad.coverage.y - during.coverage.y);

      assert.ok(
        lineageShift <= 4,
        `Female Lineage height shifted by ${lineageShift}px (loading=${during.lineage.height}px -> loaded=${afterLoad.lineage.height}px)`
      );
      assert.ok(
        ancestryShift <= 4,
        `Female Ancestral Roots height shifted by ${ancestryShift}px (loading=${during.ancestry.height}px -> loaded=${afterLoad.ancestry.height}px)`
      );
      assert.ok(
        coverageYShift <= 6,
        `Female Coverage section y shifted by ${coverageYShift}px (loading=${during.coverage.y}px -> loaded=${afterLoad.coverage.y}px)`
      );
    });
  });

  test("microarray file detail: Microarray stats holds height while saved stats load", async (t) => {
    await withControlledPage(t, { viewport: { width: 1440, height: 900 } }, async (page, { releaseSavedResults }) => {
      await page.goto(`${sharedUrl}/next/people/${slugFor(toniId)}/files/${slugFor(toniKitId)}`, {
        waitUntil: "domcontentloaded",
      });
      await page.getByRole("heading", { level: 1, name: "23andme_v5.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
      const statsSection = page.locator("#person-microarray-stats");
      await statsSection.waitFor();
      await statsSection.getByText("Checking saved details…").waitFor();

      const measureMicroarray = () =>
        page.evaluate(() => {
          const stats = document.querySelector("#person-microarray-stats .microarray-stats");
          const results = document.querySelector("#file-results-jobs");
          const rect = (el) => {
            if (!el) return null;
            const box = el.getBoundingClientRect();
            return { y: Math.round(box.y * 10) / 10, height: Math.round(box.height * 10) / 10 };
          };
          return {
            stats: rect(stats),
            results: rect(results),
            busy: stats?.getAttribute("aria-busy") ?? null,
          };
        });

      const during = await measureMicroarray();
      assert.equal(during.busy, "true", "Expected Microarray stats card to set aria-busy while loading");
      // #2907 B14: retain measured-fact placeholders, not copies of the header's known chip/build.
      assert.equal(await statsSection.getByText("23andMe v5", { exact: true }).count(), 0); // locator-guard: dynamic — fixture chip label
      assert.equal(await statsSection.locator(".skeleton-bar").count(), 6);
      assert.equal(
        await statsSection
          .getByText(
            "Calculate microarray stats to see chip revision, call rate, zygosity, and inferred sex for this file."
          )
          .count(),
        0,
        "Empty measure prompt must not flash while saved microarray stats are still loading"
      );

      releaseSavedResults();
      await statsSection.getByText("23andMe v5", { exact: true }).waitFor(); // locator-guard: dynamic — fixture chip label
      await statsSection.getByText("638,529", { exact: true }).waitFor(); // locator-guard: dynamic — fixture marker count

      const afterLoad = await measureMicroarray();
      assert.equal(afterLoad.busy, null, "Expected Microarray stats aria-busy cleared after load");
      const statsShift = Math.abs(afterLoad.stats.height - during.stats.height);
      const resultsYShift = Math.abs(afterLoad.results.y - during.results.y);

      assert.ok(
        statsShift <= 6,
        `Microarray stats height shifted by ${statsShift}px (loading=${during.stats.height}px -> loaded=${afterLoad.stats.height}px)`
      );
      assert.ok(
        resultsYShift <= 6,
        `File results section y shifted by ${resultsYShift}px (loading=${during.results.y}px -> loaded=${afterLoad.results.y}px)`
      );
    });
  });
});
