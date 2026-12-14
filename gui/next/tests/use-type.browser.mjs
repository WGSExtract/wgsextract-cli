import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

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

test(
  "#2615: first-launch setup lets users self-certify use_type while staying strictly offline",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1024, height: 860 } });
    const outbound = [];
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/*", (route) => {
      const target = new URL(route.request().url());
      if (target.origin !== url) {
        outbound.push(target.href);
        return route.abort();
      }
      return route.continue();
    });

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

    await page.goto(`${url}/next/`);
    await page.getByRole("heading", { name: "Welcome to WGS Extract" }).waitFor();
    const useTypeGroup = page.getByRole("group", { name: "Intended use" });
    await useTypeGroup.waitFor();
    assert.equal(await useTypeGroup.getByRole("radio", { name: /Personal/ }).isChecked(), true);
    await page.getByText(/your own statement, stays on this computer/).waitFor();

    await useTypeGroup.getByRole("radio", { name: /Commercial/ }).click();
    await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
    assert.equal(savedPatches.length, 1);
    assert.deepEqual(savedPatches[0].values, { use_type: "commercial" });
    assert.equal(values.use_type, "commercial");

    await page.getByRole("button", { name: "Stay offline" }).click();
    await page.getByRole("link", { name: "Continue to Library" }).waitFor();
    assert.deepEqual(outbound, []);
    await assertMainFits(page);
  }
);

test(
  "#2615: changing use_type in Settings disables restricted downloads, programs, tools, options, and gene.iobio with licence details",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1100, height: 900 } });
    const outbound = [];
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/*", (route) => {
      const target = new URL(route.request().url());
      if (target.origin !== url) {
        outbound.push(target.href);
        return route.abort();
      }
      return route.continue();
    });

    const rawStrings = await readFile(
      new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url),
      "utf8"
    );
    const geneStrings = Object.fromEntries(
      Array.from(rawStrings.matchAll(/^"gene\.([^"]+)" = ("(?:\\.|[^"\\])*")/gm), ([, key, value]) => [
        key,
        JSON.parse(value),
      ])
    );

    let values = { output_directory: "", temp_directory: "", keep_awake: false, use_type: "personal" };
    const network = { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false };
    const personId = "first";
    const vcfFile = {
      id: "c".repeat(64),
      name: "calls.vcf.gz",
      kind: "VCF",
      tag: "VCF",
      location: "/allowed/calls.vcf.gz",
      size_bytes: 100,
      status: "ready",
    };

    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route(/\/v1\/library(\?|$)/, (route) =>
      route.fulfill({
        json: {
          people: [{ id: personId, name: "First person", files: [vcfFile] }],
          unassigned: [],
          unlisted: [],
        },
      })
    );
    await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { geneStrings } } }));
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
    await page.route("**/v1/ops", (route) =>
      route.fulfill({
        json: {
          ops: [
            { op: "annotate/cadd", kind: "job", summary: "CADD" },
            { op: "annotate/chain", kind: "job", summary: "Annotation chain" },
            { op: "annotate/clinvar", kind: "job", summary: "ClinVar" },
            { op: "annotate/pharmgkb", kind: "job", summary: "PharmGKB" },
            { op: "health/acmg", kind: "job", summary: "ACMG" },
            { op: "health/cyp2d6", kind: "job", summary: "CYP2D6" },
            { op: "health/hla", kind: "job", summary: "HLA" },
            { op: "health/pgs", kind: "job", summary: "PGS" },
            { op: "lineage/mt", kind: "job", summary: "mtDNA" },
            { op: "reads/basecall", kind: "job", summary: "Basecall" },
          ],
        },
      })
    );
    const schemas = {
      "annotate/cadd": {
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
        op: "annotate/chain",
        kind: "job",
        summary: "Annotation chain",
        params: {
          type: "object",
          required: ["input", "annotations"],
          properties: {
            input: { type: "string", format: "path" },
            annotations: { type: "string" },
          },
        },
      },
      "lineage/mt": {
        op: "lineage/mt",
        kind: "job",
        summary: "mtDNA",
        params: {
          type: "object",
          required: ["input"],
          properties: {
            input: { type: "string", format: "path" },
            tree: { type: "string", enum: ["phylotree-rcrs", "mitotree-rcrs"], default: "phylotree-rcrs" },
          },
        },
      },
      "health/pgs": {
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
    await page.route(/\/v1\/ops\/.+/, (route) => {
      const op = decodeURIComponent(new URL(route.request().url()).pathname.replace(/^\/v1\/ops\//, ""));
      return route.fulfill({
        json: schemas[op] ?? { op, kind: "job", summary: op, params: { type: "object", properties: {} } },
      });
    });
    await page.route("**/v1/system", (route) => route.fulfill({ json: { cpus: 4, memory_gb: 16 } }));
    await page.route("**/api/gene/open", (route) => route.fulfill({ json: { document: fixtureGene } }));
    const iobioCalls = [];
    await page.route("**/api/gene/iobio/open", (route) => {
      iobioCalls.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });

    // 1. Switch use_type from personal to commercial in Settings.
    await page.goto(`${url}/next/settings`);
    const useTypeGroup = page.getByRole("group", { name: "Intended use" });
    await useTypeGroup.waitFor();
    assert.equal(await useTypeGroup.getByRole("radio", { name: /Personal/ }).isChecked(), true);
    await useTypeGroup.getByRole("radio", { name: /Commercial/ }).click();
    await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
    assert.equal(values.use_type, "commercial");

    // 2. References / Data downloads: restricted datasets disabled with licence summary & terms URL; unrestricted enabled.
    await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Reference data" }).click();
    const dataTable = page.getByRole("table", { name: "Reference data" });
    await dataTable.waitFor();

    const caddRow = dataTable
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
    await caddRow.getByText("Unavailable for commercial use.").waitFor();
    await caddRow.getByText("https://cadd.gs.washington.edu/license", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.equal(await caddRow.getByRole("button", { name: "Install CADD · GRCh38" }).isDisabled(), true); // locator-guard: dynamic — composed reference name and build

    const pharmgkbRow = dataTable
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "PharmGKB", exact: true }) });
    await pharmgkbRow.getByText("Unavailable for commercial use.").waitFor();
    await pharmgkbRow.getByText("https://www.clinpgx.org/page/dataUsagePolicy", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.equal(await pharmgkbRow.getByRole("button", { name: "Install PharmGKB" }).isDisabled(), true); // locator-guard: dynamic — composed reference name

    const clinvarRow = dataTable
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "ClinVar", exact: true }) });
    assert.equal(await clinvarRow.getByText("Unavailable for commercial use.").count(), 0);
    assert.equal(await clinvarRow.getByRole("button", { name: "Install ClinVar" }).isDisabled(), false); // locator-guard: dynamic — composed reference name

    const bootstrapRow = dataTable
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "Starter reference files", exact: true }) });
    assert.equal(await bootstrapRow.getByText("Unavailable for commercial use.").count(), 0);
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
    await doradoRow
      .getByText("https://github.com/nanoporetech/dorado/blob/v2.2.0/LICENCE.txt", { exact: true }) // locator-guard: dynamic — policy licence URL
      .first()
      .waitFor();
    await doradoRow.getByText("Review license for dorado", { exact: true }).click();
    assert.equal(await doradoRow.getByRole("button", { name: "Accept license and install" }).isDisabled(), true);

    const vepRow = programsTable
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "vep", exact: true }) }); // locator-guard: dynamic — fixture program name
    await vepRow.getByText("Install vep", { exact: true }).click();
    assert.equal(await vepRow.getByRole("button", { name: "Download and install" }).isDisabled(), false);

    // 4. Tools / Task forms: operation-level block (CADD) and option-level block (combined scores + mtDNA tree).
    await page.goto(`${url}/next/task/annotate?tool=scores&op=annotate%2Fcadd`);
    await page.getByRole("status").filter({ hasText: "Unavailable for commercial use." }).first().waitFor();
    await page.getByText("https://cadd.gs.washington.edu/license", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);

    await page.goto(`${url}/next/task/annotate?tool=scores&op=annotate%2Fchain`);
    const scoresGroup = page.getByRole("group", { name: "Which scores" });
    await scoresGroup.waitFor();
    assert.equal(await scoresGroup.getByRole("checkbox", { name: /CADD/ }).isDisabled(), true);
    assert.equal(await scoresGroup.getByRole("checkbox", { name: /REVEL/ }).isDisabled(), true);
    assert.equal(await scoresGroup.getByRole("checkbox", { name: /SpliceAI/ }).isDisabled(), true);
    assert.equal(await scoresGroup.getByRole("checkbox", { name: /AlphaMissense/ }).isDisabled(), false);
    assert.equal(await scoresGroup.getByRole("checkbox", { name: /gnomAD frequencies/ }).isDisabled(), false);
    await scoresGroup.getByText("https://sites.google.com/site/revelgenomics/", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL

    await page.goto(`${url}/next/task/haplogroups?tool=mt-haplogroup`);
    await page.getByText("https://github.com/genebygene/mitotree/blob/main/LICENSE", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.equal(
      await page.locator('input[type="radio"][value="mitotree-rcrs"], option[value="mitotree-rcrs"]').isDisabled(),
      true
    );
    assert.equal(
      await page.locator('input[type="radio"][value="phylotree-rcrs"], option[value="phylotree-rcrs"]').isDisabled(),
      false
    );

    // Restricted PGS Catalog score (academic-only PGS000027) blocks under commercial and shows licence URL.
    await page.goto(`${url}/next/task/pgs`);
    await page.locator("#tool-field-pgs_id").fill("PGS000027");
    await page.getByText("https://www.pgscatalog.org/rest/score/PGS000027/", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);

    // 5. Gene page: gene.iobio button disabled with licence summary & terms URL.
    await page.goto(`${url}/next/gene/${slugFor(personId)}`);
    await page.getByLabel("Gene symbol").fill("BRCA1");
    await page.getByRole("button", { name: "Show gene", exact: true }).click();
    await page.getByRole("heading", { name: /BRCA1 on hg38/ }).waitFor();
    const iobioBtn = page.getByRole("button", { name: /gene\.iobio licence/ });
    assert.equal(await iobioBtn.isDisabled(), true);
    await page.getByText("Unavailable for commercial use.").waitFor();
    await page.getByText("https://gene.iobio.io/", { exact: true }).waitFor(); // locator-guard: dynamic — policy licence URL
    assert.deepEqual(iobioCalls, []);

    // 6. Switching to academic in Settings immediately re-enables CADD download and gene.iobio without reload.
    await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Settings" }).click();
    await page
      .getByRole("group", { name: "Intended use" })
      .getByRole("radio", { name: /Academic/ })
      .click();
    await page.getByRole("status").filter({ hasText: "Intended use saved." }).waitFor();
    assert.equal(values.use_type, "academic");

    await page.getByRole("navigation", { name: "WGS Extract" }).getByRole("link", { name: "Reference data" }).click();
    const caddAcademic = page
      .getByRole("table", { name: "Reference data" })
      .getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: "CADD", exact: true }) });
    await caddAcademic.waitFor();
    assert.equal(await caddAcademic.getByText("Unavailable for commercial use.").count(), 0);
    assert.equal(await caddAcademic.getByRole("button", { name: "Install CADD · GRCh38" }).isDisabled(), false); // locator-guard: dynamic — composed reference name and build

    await page.goto(`${url}/next/gene/${slugFor(personId)}`);
    await page.getByRole("heading", { name: /BRCA1 on hg38/ }).waitFor();
    assert.equal(await page.getByRole("button", { name: /gene\.iobio licence/ }).isDisabled(), false);
    assert.deepEqual(outbound, []);
  }
);
