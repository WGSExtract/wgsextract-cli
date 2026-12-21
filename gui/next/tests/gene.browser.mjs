import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { launchBrowser, assertMainFits, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withGenePage(browser, url, strings, { reads, calls, other }, fn) {
  const origin = new URL(url).origin;
  const context = await browser.newContext({ viewport: { width: 1100, height: 950 } });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    const external = [];
    await context.route("**/*", (route) => {
      if (new URL(route.request().url()).origin === origin) return route.continue();
      external.push(route.request().url());
      return route.abort();
    });
    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-host";
    });
    await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { geneStrings: strings } } }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          ui: "next",
          path: "/fixture/config.toml",
          target: "/fixture/config.toml",
          workspace: "/fixture",
          bundleWorkspace: "/fixture/app",
          network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    await page.route(/\/v1\/library\?/, (route) =>
      route.fulfill({
        json: {
          people: [
            { id: "first", name: "First person", files: [reads, calls] },
            { id: "second", name: "Second person", files: [other] },
          ],
          unassigned: [],
        },
      })
    );
    const requests = [];
    await page.route("**/api/gene/open", (route) => {
      const body = route.request().postDataJSON();
      requests.push(body);
      return route.fulfill({
        json: {
          document: fixtureGene,
          ...(body.export && { exportPath: "/allowed/local-export.tsv", exportRows: 1 }),
        },
      });
    });
    const handoffs = [];
    await page.route("**/api/gene/iobio/open", (route) => {
      handoffs.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });
    const viewerRequests = [];
    await page.route("**/api/viewer/open-context", (route) => {
      viewerRequests.push(route.request().postDataJSON());
      return route.fulfill({ json: { problem: "trackMissing" } });
    });
    result = await fn({ page, external, requests, handoffs, viewerRequests });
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
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "Gene page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Gene page teardown failed");
  }
  return result;
}

test(
  "Gene exploration keeps one person's evidence local, restores the filter, and asks every iobio launch",
  { timeout: 60_000 },
  async (t) => {
    const [url, browser, raw] = await runConcurrent([
      startPreview(t),
      launchBrowser(t),
      readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8"),
    ]);
    const strings = Object.fromEntries(
      Array.from(raw.matchAll(/^"gene\.([^"]+)" = ("(?:\\.|[^"\\])*")/gm), ([, key, value]) => [key, JSON.parse(value)])
    );
    const reads = genomeFile("b", "reads.bam", "BAM");
    const calls = genomeFile("c", "calls.vcf.gz", "VCF");
    const other = genomeFile("d", "other.vcf.gz", "VCF");
    const geneUrl = `${url}/next/gene/${slugFor("first")}`;

    await withGenePage(
      browser,
      url,
      strings,
      { reads, calls, other },
      async ({ page, external, requests, handoffs, viewerRequests }) => {
        await page.goto(geneUrl, { waitUntil: "domcontentloaded" });
        await page.getByLabel("Gene symbol").fill("RNF53");
        await page.getByLabel("Aligned reads (BAM or CRAM)").selectOption(reads.id);
        const vcf = page.getByLabel("Variants (VCF)");
        assert.equal(await vcf.getByRole("option", { name: other.name }).count(), 0);
        await vcf.selectOption(calls.id);
        await page.getByLabel("Callable depth").fill("20");
        await page.getByRole("button", { name: "Show gene", exact: true }).click();
        await page.getByRole("heading", { name: /BRCA1 on hg38/ }).waitFor();
        const coverage = page.getByRole("region", { name: "Read coverage", exact: true }).last();
        await coverage.getByRole("cell", { name: "No coverage data" }).waitFor();
        await assertMainFits(page);
        await page.getByLabel("Show", { exact: true }).selectOption("clinvar_plp");
        await page.getByText("Showing 1 of 2 variants.").waitFor();
        await page.getByText("Where each annotation comes from").click();
        await page.getByText("##fixture_clinvar").waitFor(); // locator-guard: dynamic — fixture result value
        await page.getByRole("button", { name: "Export TSV" }).click();
        await page.getByText(/Saved 1 rows/).waitFor();
        assert.deepEqual(requests, [
          { gene: "RNF53", alignment: reads.location, vcf: calls.location, minDepth: 20 },
          { gene: "RNF53", alignment: reads.location, vcf: calls.location, minDepth: 20, export: "clinvar-plp" },
        ]);
        await page.getByRole("button", { name: "Open in genome viewer: chr17:130", exact: true }).click(); // locator-guard: dynamic — fixture variant position
        await page
          .getByRole("alert")
          .getByText(/was moved/)
          .waitFor();
        assert.deepEqual(viewerRequests, [
          { source: "library", fileId: reads.id, locus: "chr17:130-131", build: "hg38" },
        ]);
        await page.getByRole("button", { name: "Back to the gene page" }).click();

        const review = page.getByRole("button", { name: /Open external gene\.iobio site/ });
        const dialog = page.getByRole("dialog");
        await review.click();
        await dialog.getByText(/Frameshift Genomics/).waitFor();
        await dialog.getByText(/gene\.iobio\.io.*BRCA1.*GRCh38.*waygate\.iobio\.io/).waitFor();
        await dialog.getByRole("button", { name: "Cancel" }).click();
        await dialog.waitFor({ state: "hidden" });
        assert.deepEqual(handoffs, []);
        await review.click();
        await dialog.getByRole("button", { name: "Accept and open gene.iobio" }).click();
        await dialog.waitFor({ state: "hidden" });
        assert.deepEqual(handoffs, [{ gene: "BRCA1", build: "hg38", consentVersion: 2 }]);
        await review.click();
        await dialog.waitFor();
        await page.keyboard.press("Escape");
        await dialog.waitFor({ state: "hidden" });
        assert.equal(handoffs.length, 1);

        await page.reload({ waitUntil: "domcontentloaded" });
        await page.getByText("Showing 1 of 2 variants.").waitFor();
        assert.equal(await page.getByLabel("Gene symbol").inputValue(), "RNF53");
        assert.equal(await vcf.inputValue(), calls.id);
        assert.deepEqual(external, []);
      }
    );
  }
);

function genomeFile(char, name, kind) {
  return { id: char.repeat(64), name, kind, location: `/allowed/${name}`, size_bytes: 10, status: "ready" };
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
        exons: [
          [100, 140],
          [180, 200],
        ],
      },
    ],
  },
  coverage: {
    status: "ok",
    threshold: 20,
    gene: { mean: 10, min: 0, callableFraction: 0.4 },
    bins: [],
    exons: [{ start: 100, end: 140, mean: 23, min: 5, callableFraction: 0.8, below: true }],
  },
  variants: {
    status: "ok",
    file: "/allowed/calls.vcf.gz",
    annotations: ["clinvar"],
    provenance: [{ annotation: "clinvar", header: ["##fixture_clinvar"] }],
    rareAF: 0.01,
    acmgDisclaimer: "",
    total: 2,
    truncated: false,
    rows: [
      {
        values: { chrom: "chr17", pos: 130, ref: "AG", alt: "A", clinvar_significance: "Pathogenic" },
        filters: ["clinvar_plp"],
      },
      { values: { chrom: "chr17", pos: 190, ref: "A", alt: "C" }, filters: [] },
    ],
  },
  notices: [],
};
