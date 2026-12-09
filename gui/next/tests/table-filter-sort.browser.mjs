import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function createPage(t, options = {}, network = { mode: "off", consent: "deferred", allowUpdateChecks: false }) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 860 }, ...options });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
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
        remote: false,
        network,
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      },
    })
  );
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  return { page, url };
}

function libraryFixture() {
  return {
    version: "sort-fixture",
    people: [
      {
        id: "zoe",
        name: "Zoe",
        files: [
          {
            id: "z1",
            name: "zoe.cram",
            location: "/f/zoe.cram",
            kind: "CRAM",
            size_bytes: 1000,
            status: "ready",
            build: "GRCh38",
            depth: 9.5,
          },
          {
            id: "z2",
            name: "zoe.vcf.gz",
            location: "/f/zoe.vcf.gz",
            kind: "VCF",
            size_bytes: 500,
            status: "ready",
            build: "GRCh38",
          },
        ],
      },
      {
        id: "ada",
        name: "Ada",
        files: [
          {
            id: "a1",
            name: "ada.bam",
            location: "/f/ada.bam",
            kind: "BAM",
            size_bytes: 2000,
            status: "ready",
            build: "GRCh37",
            depth: 32,
          },
        ],
      },
      {
        id: "ben",
        name: "Ben",
        files: [],
      },
    ],
    unassigned: [],
  };
}

function referencesFixture() {
  return {
    status: {
      referenceLibrary: { path: "/fixtures/ref", exists: true },
      referenceGenomeLibrary: { path: "/fixtures/genomes", available: true },
      genomes: [
        {
          name: "hs38.fa.gz",
          sizeBytes: 3_100_000_000,
          configured: true,
          faiIndex: true,
          gziIndex: true,
          bwaIndex: false,
          bwaMem2Index: false,
          bwaMem3Index: false,
        },
        {
          name: "custom.fa",
          sizeBytes: 500_000,
          faiIndex: false,
          bwaIndex: false,
          bwaMem2Index: false,
          bwaMem3Index: false,
        },
      ],
      annotations: {
        clinvar: { hg38: { installed: true }, hg19: { installed: false } },
      },
      managedResources: {
        hg38: { dbsnp: "installed", "gene-map": "missing", cytobands: "missing" },
        hg19: { dbsnp: "unindexed", "gene-map": "missing", cytobands: "missing" },
      },
      bootstrap: { installedVersion: "1.0", availableVersion: "2.0", updateAvailable: true },
      vepCache: { versions: ["116_GRCh38"], states: { "116_GRCh38": "installed" }, path: "/fixtures/vep" },
    },
    listing: {
      genomes: [
        { code: "hs38", file: "hs38.fa.gz", build: "hg38", status: "installed", size_bytes: 3_100_000_000 },
        {
          code: "hs38d1",
          file: "hs38d1.fa.gz",
          build: "hg38",
          status: "missing",
          size_bytes: 0,
          remote_bytes: 1_000_000_000,
        },
        { code: "T2Tv20", file: "chm13v2.0.fa.gz", build: "t2t", status: "missing", size_bytes: 0 },
      ],
    },
    removalAllowed: false,
    resourceRemovalAllowed: false,
    downloadsAvailable: true,
  };
}

function toolsFixture() {
  return {
    status: "ok",
    cliVersion: "1.2.3",
    tools: [
      { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
      { name: "bcftools", group: "mandatory", status: "installed", version: "1.9" },
      { name: "plink2", group: "optional", status: "installed", version: "2.0.0", environment: "jartools" },
      { name: "sniffles", group: "optional", status: "missing", environment: "longread", canInstall: true },
      { name: "pbsv", group: "optional", status: "missing", environment: "longread", canInstall: true },
    ],
  };
}

test(
  "#2200: Library, Reference genomes, Reference data and Installed programs support keyboard sorting, numeric order, keyword filtering and reset",
  { timeout: 90_000 },
  async (t) => {
    const { page, url } = await createPage(t);
    await page.route("**/v1/library?include_unlisted=1", (route) => route.fulfill({ json: libraryFixture() }));
    await page.route("**/api/next/references", (route) => route.fulfill({ json: referencesFixture() }));
    await page.route("**/api/next/tools", (route) => route.fulfill({ json: toolsFixture() }));

    // 1. Library table: keyboard-operated numeric coverage sort, text sort, reset, filter & clear.
    await page.goto(`${url}/next/`);
    const libraryTable = page.getByRole("table", { name: "Library" });
    await libraryTable.waitFor();
    const personNames = () => libraryTable.locator("tbody tr.person-summary-row a.person-link").allTextContents();
    assert.deepEqual(await personNames(), ["Ada", "Ben", "Zoe"]);

    const resetOrder = page.getByRole("button", { name: "Reset order", exact: true });
    assert.equal(await resetOrder.isDisabled(), true);

    const coverageHeader = libraryTable.getByRole("columnheader", { name: "Coverage" });
    const coverageButton = coverageHeader.getByRole("button", { name: "Coverage", exact: true });
    assert.equal(await coverageHeader.getAttribute("aria-sort"), "none");

    await coverageButton.focus();
    await page.keyboard.press("Enter");
    assert.equal(await coverageHeader.getAttribute("aria-sort"), "ascending");
    assert.equal(await resetOrder.isDisabled(), false);
    assert.deepEqual(await personNames(), ["Zoe", "Ada", "Ben"]);

    await page.keyboard.press("Space");
    assert.equal(await coverageHeader.getAttribute("aria-sort"), "descending");
    assert.deepEqual(await personNames(), ["Ada", "Zoe", "Ben"]);

    const personHeader = libraryTable.getByRole("columnheader", { name: "Person" });
    const personButton = personHeader.getByRole("button", { name: "Person", exact: true });
    await personButton.click();
    assert.equal(await personHeader.getAttribute("aria-sort"), "ascending");
    assert.equal(await coverageHeader.getAttribute("aria-sort"), "none");
    await personButton.click();
    assert.equal(await personHeader.getAttribute("aria-sort"), "descending");
    assert.deepEqual(await personNames(), ["Zoe", "Ben", "Ada"]);

    await resetOrder.click();
    assert.equal(await personHeader.getAttribute("aria-sort"), "none");
    assert.equal(await resetOrder.isDisabled(), true);
    assert.deepEqual(await personNames(), ["Ada", "Ben", "Zoe"]);

    const librarySearch = page.getByRole("searchbox", { name: "Filter people or files", exact: true });
    await librarySearch.fill("ada grch37");
    await page.getByRole("status").filter({ hasText: "Showing 1 of 3" }).waitFor();
    assert.deepEqual(await personNames(), ["Ada"]);

    await librarySearch.fill("no-match-anywhere");
    await page.getByText("No people or files match this filter.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Clear filters", exact: true }).click();
    assert.deepEqual(await personNames(), ["Ada", "Ben", "Zoe"]);

    // 2. Reference genomes table: numeric byte size sorting + default order reset + keyword filter.
    await page.goto(`${url}/next/references/genomes`);
    const genomesTable = page.getByRole("table", { name: "Reference genomes" });
    await genomesTable.waitFor();
    const genomeNames = () =>
      genomesTable.locator('tbody tr th[scope="row"] .inventory-row-title > span:first-child').allTextContents();
    const defaultGenomes = await genomeNames();
    assert.equal(defaultGenomes.length, 4);

    const genomeReset = page.getByRole("button", { name: "Reset order", exact: true });
    assert.equal(await genomeReset.isDisabled(), true);

    const sizeHeader = genomesTable.getByRole("columnheader", { name: "Size" });
    await sizeHeader.getByRole("button", { name: "Size", exact: true }).click();
    assert.equal(await sizeHeader.getAttribute("aria-sort"), "ascending");
    // 500 KB (custom.fa) < 1 GB (hs38d1) < 3.1 GB (hs38), unknown size (T2T) last.
    const sizeAsc = await genomeNames();
    assert.equal(sizeAsc[0], "custom.fa");
    assert.match(sizeAsc[1], /hs38d1/);
    assert.match(sizeAsc[2], /hs38/);
    assert.match(sizeAsc[3], /T2T/);

    await sizeHeader.getByRole("button", { name: "Size", exact: true }).click();
    assert.equal(await sizeHeader.getAttribute("aria-sort"), "descending");
    const sizeDesc = await genomeNames();
    assert.match(sizeDesc[0], /hs38(?!d1)/);
    assert.match(sizeDesc[1], /hs38d1/);
    assert.equal(sizeDesc[2], "custom.fa");
    assert.match(sizeDesc[3], /T2T/);

    await genomeReset.click();
    assert.equal(await sizeHeader.getAttribute("aria-sort"), "none");
    assert.deepEqual(await genomeNames(), defaultGenomes);

    const genomeSearch = page.getByRole("searchbox", { name: "Filter reference genomes", exact: true });
    await genomeSearch.fill("grch38 hs38d1");
    await page.getByRole("status").filter({ hasText: "Showing 1 of 4" }).waitFor();
    assert.equal((await genomeNames()).length, 1);

    await genomeSearch.fill("nonexistent-genome");
    await page.getByText("No items match this filter.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Clear filters", exact: true }).click();
    assert.deepEqual(await genomeNames(), defaultGenomes);

    // 3. Reference data table: text column sort, reset, multi-word filter & clear.
    await page.goto(`${url}/next/references/data`);
    const dataTable = page.getByRole("table", { name: "Reference data" });
    await dataTable.waitFor();
    const dataNames = () =>
      dataTable.locator('tbody tr th[scope="row"] .inventory-row-title > span:first-child').allTextContents();
    const defaultData = await dataNames();
    assert.ok(defaultData.length >= 4);

    const dataNameHeader = dataTable.getByRole("columnheader", { name: "Reference" });
    await dataNameHeader.getByRole("button", { name: "Reference", exact: true }).click();
    assert.equal(await dataNameHeader.getAttribute("aria-sort"), "ascending");
    const dataAsc = await dataNames();
    assert.notDeepEqual(dataAsc, defaultData);
    assert.deepEqual(
      dataAsc,
      [...dataAsc].sort((a, b) => a.localeCompare(b, "en", { numeric: true, sensitivity: "base" }))
    );

    await page.getByRole("button", { name: "Reset order", exact: true }).click();
    assert.equal(await dataNameHeader.getAttribute("aria-sort"), "none");
    assert.deepEqual(await dataNames(), defaultData);

    const dataSizeHeader = dataTable.getByRole("columnheader", { name: "Size" });
    await dataSizeHeader.getByRole("button", { name: "Size", exact: true }).click();
    assert.equal(await dataSizeHeader.getAttribute("aria-sort"), "ascending");
    assert.match((await dataNames())[0], /Cytobands/);
    await dataSizeHeader.getByRole("button", { name: "Size", exact: true }).click();
    assert.equal(await dataSizeHeader.getAttribute("aria-sort"), "descending");
    assert.equal((await dataNames())[0], "VEP cache");
    await page.getByRole("button", { name: "Reset order", exact: true }).click();
    assert.equal(await dataSizeHeader.getAttribute("aria-sort"), "none");
    assert.deepEqual(await dataNames(), defaultData);

    const dataSearch = page.getByRole("searchbox", { name: "Filter reference data", exact: true });
    await dataSearch.fill("dbsnp grch38");
    await page
      .getByRole("status")
      .filter({ hasText: `Showing 1 of ${defaultData.length}` })
      .waitFor();
    assert.deepEqual(await dataNames(), ["dbSNP common rsIDs · GRCh38"]);

    await dataSearch.fill("no-matching-data");
    await page.getByText("No items match this filter.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Clear filters", exact: true }).click();
    assert.deepEqual(await dataNames(), defaultData);

    // 4. Installed programs table: natural version sort flattens groups and Reset order restores shared environment grouping.
    await page.goto(`${url}/next/programs`);
    const toolsTable = page.getByRole("table", { name: "Required and optional programs" });
    await toolsTable.waitFor();
    const toolNames = () =>
      toolsTable.locator('tbody tr th[scope="row"] .inventory-row-title > span:first-child').allTextContents();
    assert.equal(await toolsTable.locator("tr.tool-group").count(), 1);
    const defaultTools = await toolNames();

    const versionHeader = toolsTable.getByRole("columnheader", { name: "Version" });
    await versionHeader.getByRole("button", { name: "Version", exact: true }).click();
    assert.equal(await versionHeader.getAttribute("aria-sort"), "ascending");
    assert.equal(await toolsTable.locator("tr.tool-group").count(), 0);
    // Natural numeric version sort: 1.9 (bcftools) < 1.21 (samtools) < 2.0.0 (plink2), missing versions last.
    assert.deepEqual(await toolNames(), ["bcftools", "samtools", "plink2", "pbsv", "sniffles"]);

    await page.getByRole("button", { name: "Reset order", exact: true }).click();
    assert.equal(await versionHeader.getAttribute("aria-sort"), "none");
    assert.equal(await toolsTable.locator("tr.tool-group").count(), 1);
    assert.deepEqual(await toolNames(), defaultTools);

    const toolSearch = page.getByRole("searchbox", { name: "Filter programs", exact: true });
    await toolSearch.fill("bcftools installed");
    await page.getByRole("status").filter({ hasText: "Showing 1 of 5" }).waitFor();
    assert.deepEqual(await toolNames(), ["bcftools"]);

    await toolSearch.fill("no-matching-tool");
    await page.getByText("No programs match this filter.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Clear filters", exact: true }).click();
    assert.deepEqual(await toolNames(), defaultTools);

    await assertMainFits(page);
  }
);

test(
  "#2200: sorting a shared tool environment preserves the requested tool install action",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await createPage(t, {}, { mode: "full", consent: "accepted", allowUpdateChecks: false });
    let installed = false;
    await page.route("**/api/next/tools", (route) =>
      route.fulfill({
        json: {
          status: "ok",
          cliVersion: "1.2.3",
          tools: [
            { name: "samtools", group: "mandatory", status: "installed", version: "1.21" },
            ...["pbsv", "sniffles"].map((name) => ({
              name,
              group: "optional",
              status: installed ? "installed" : "missing",
              environment: "pacbio",
              canInstall: !installed,
              canUninstall: installed,
            })),
          ],
        },
      })
    );
    const received = [];
    await page.route("**/api/next/setup/tool/stream", (route) => {
      const { tool, action } = route.request().postDataJSON();
      received.push({ tool, action });
      installed = action === "install";
      return route.fulfill({
        contentType: "application/x-ndjson",
        body: `${JSON.stringify({ type: "complete", result: { exitCode: 0 } })}\n`,
      });
    });

    await page.goto(`${url}/next/programs?tool=sniffles`);
    const toolsTable = page.getByRole("table", { name: "Required and optional programs" });
    await toolsTable.waitFor();
    const snifflesRow = toolsTable.getByRole("row", { name: /^sniffles/ });
    await snifflesRow.getByText("Install sniffles", { exact: true }).waitFor();

    await toolsTable
      .getByRole("columnheader", { name: "Program" })
      .getByRole("button", { name: "Program", exact: true })
      .click();
    assert.equal(await toolsTable.locator("tr.tool-group").count(), 0);

    await snifflesRow.getByText("Install sniffles", { exact: true }).waitFor();
    assert.equal(await snifflesRow.getByText("Install pbsv", { exact: true }).count(), 0);
    await toolsTable.getByRole("row", { name: /^pbsv/ }).getByText("Install environment", { exact: true }).waitFor();

    await snifflesRow.getByRole("button", { name: "Download and install" }).click();
    await snifflesRow.getByRole("cell", { name: "Installed", exact: true }).waitFor();
    assert.deepEqual(received, [{ tool: "sniffles", action: "install" }]);
  }
);

test(
  "#2200: narrow viewports expose an accessible sort control without horizontal overflow",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await createPage(t, { viewport: { width: 390, height: 844 } });
    await page.route("**/v1/library?include_unlisted=1", (route) => route.fulfill({ json: libraryFixture() }));
    await page.route("**/api/next/references", (route) => route.fulfill({ json: referencesFixture() }));

    const headerTabIndices = (table) =>
      table
        .locator("thead button.table-sort-button")
        .evaluateAll((buttons) => buttons.map((button) => button.getAttribute("tabindex")));

    await page.goto(`${url}/next/references/genomes`);
    const genomesTable = page.getByRole("table", { name: "Reference genomes" });
    await genomesTable.waitFor();
    const genomeNames = () =>
      genomesTable.locator('tbody tr th[scope="row"] .inventory-row-title > span:first-child').allTextContents();
    const defaultGenomes = await genomeNames();

    assert.equal(await genomesTable.getByRole("columnheader", { name: "Size" }).count(), 1);
    const genomeHeaderTabs = await headerTabIndices(genomesTable);
    assert.ok(genomeHeaderTabs.length > 0);
    assert.ok(genomeHeaderTabs.every((value) => value === "-1"));

    const sortSelect = page.getByRole("combobox", { name: "Sort", exact: true });
    await sortSelect.waitFor({ state: "visible" });
    await sortSelect.selectOption("size");
    assert.equal((await genomeNames())[0], "custom.fa");

    const directionToggle = page.getByRole("button", { name: "Sort direction: Ascending", exact: true });
    await directionToggle.click();
    assert.match((await genomeNames())[0], /hs38(?!d1)/);

    await page.getByRole("button", { name: "Reset order", exact: true }).click();
    assert.deepEqual(await genomeNames(), defaultGenomes);
    await assertMainFits(page);

    await page.goto(`${url}/next/`);
    const libraryTable = page.getByRole("table", { name: "Library" });
    await libraryTable.waitFor();
    assert.equal(await libraryTable.getByRole("columnheader", { name: "Coverage" }).count(), 1);
    const libraryHeaderTabs = await headerTabIndices(libraryTable);
    assert.ok(libraryHeaderTabs.length > 0);
    assert.ok(libraryHeaderTabs.every((value) => value === "-1"));
    await page.getByRole("combobox", { name: "Sort", exact: true }).waitFor({ state: "visible" });
    await assertMainFits(page);

    await page.setViewportSize({ width: 1200, height: 860 });
    await page.waitForFunction(() =>
      [...document.querySelectorAll("thead button.table-sort-button")].every(
        (button) => button.getAttribute("tabindex") === null
      )
    );
    await page.setViewportSize({ width: 720, height: 844 });
    await page.waitForFunction(() =>
      [...document.querySelectorAll("thead button.table-sort-button")].every(
        (button) => button.getAttribute("tabindex") === "-1"
      )
    );
  }
);
