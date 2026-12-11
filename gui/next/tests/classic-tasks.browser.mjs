import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const path = { type: "string", format: "path" };
const text = { type: "string" };
const toggle = { type: "boolean", default: false };
const enumField = (...values) => ({ type: "string", enum: values });

const yfullOp = {
  op: "reads/extract",
  kind: "job",
  params: {
    required: ["input"],
    properties: {
      input: path,
      ref: path,
      outdir: path,
      region: text,
      t2t: toggle,
      y_scope: { ...enumField("primary", "associated"), default: "primary" },
      network: text,
      download: toggle,
    },
  },
};

const dfastaOp = {
  op: "consensus/dfasta",
  kind: "job",
  params: {
    required: ["input"],
    properties: {
      input: path,
      ref: path,
      output: path,
      region: text,
      sample: text,
      uncalled: { ...enumField("auto", "n", "ref"), default: "auto" },
      compress: { type: "boolean", default: true },
      network: text,
    },
  },
};

const catalogOps = [
  yfullOp,
  dfastaOp,
  { op: "microarray", kind: "job", params: { required: ["input"], properties: { input: path, formats: text } } },
  { op: "lineage/y", kind: "job", params: { required: ["input"], properties: { input: path } } },
  { op: "lineage/mt", kind: "job", params: { required: ["input"], properties: { input: path } } },
  { op: "ancestry/admixture", kind: "job", params: { required: ["input"], properties: { input: path } } },
  { op: "reads/realign", kind: "job", params: { required: ["input"], properties: { input: path } } },
  { op: "pet-align", kind: "job", params: { required: ["r1"], properties: { r1: path } } },
  { op: "analyze/comprehensive", kind: "job", params: { properties: { input: path } } },
];

function mockInventory(t2tState) {
  const installed = t2tState === true || t2tState === "installed";
  const missingDict = t2tState === "missing-dict";
  return {
    status: {
      referenceLibrary: { path: "/refs", exists: true },
      referenceGenomeLibrary: { available: true, exists: true, path: "/refs/genomes" },
      genomes:
        installed || missingDict
          ? [
              {
                name: "chm13v2.0.fa.gz",
                sizeBytes: 980_000_000,
                faiIndex: true,
                gziIndex: true,
                dictionary: !missingDict,
                bwaIndex: true,
                bwaMem2Index: false,
                bwaMem3Index: false,
              },
            ]
          : [],
      annotations: {},
      vepCache: { versions: [] },
    },
    listing: {
      genomes: [
        {
          code: "hs38",
          file: "hs38.fa.gz",
          build: "GRCh38",
          description: "GRCh38 primary assembly",
          status: "missing",
          size_bytes: 900_000_000,
        },
        {
          code: "T2Tv20",
          file: "chm13v2.0.fa.gz",
          build: "T2T CHM13",
          description: "T2T CHM13 v2.0 (PGP/HPP chrN) (Rec)",
          status: installed || missingDict ? "installed" : "missing",
          size_bytes: 980_000_000,
        },
      ],
    },
    removalAllowed: false,
    downloadsAvailable: true,
  };
}

test(
  "#2188: Person page and person Tasks page offer Generate dFASTA and YFull for suitable files, deep-linked with the file",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    const bamPerson = {
      id: "person-bam",
      name: "Gordon McDonald",
      files: [
        {
          id: "file-cram",
          name: "gordon_hg38.cram",
          location: "/fixture/gordon_hg38.cram",
          kind: "CRAM",
          build: "GRCh38",
          size_bytes: 20_000_000_000,
          status: "ready",
        },
      ],
    };
    const vcfPerson = {
      id: "person-gvcf",
      name: "Helen McDonald",
      files: [
        {
          id: "file-gvcf",
          name: "helen.g.vcf.gz",
          location: "/fixture/helen.g.vcf.gz",
          kind: "gVCF",
          build: "GRCh38",
          size_bytes: 4_000_000_000,
          status: "ready",
        },
      ],
    };
    const kitPerson = {
      id: "person-kit",
      name: "Pat Kit",
      files: [
        {
          id: "file-raw",
          name: "pat_23andme.txt",
          location: "/fixture/pat_23andme.txt",
          kind: "RAW",
          size_bytes: 16_000_000,
          status: "ready",
        },
      ],
    };

    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "2188", people: [bamPerson, vcfPerson, kitPerson], unassigned: [] } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/api/next/references", (route) => route.fulfill({ json: mockInventory(true) }));
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: catalogOps } }));
    await page.route("**/v1/ops/**", (route) => {
      const op = new URL(route.request().url()).pathname.slice(8);
      return route.fulfill({ json: catalogOps.find((item) => item.op === op) ?? catalogOps[0] });
    });
    await page.route("**/v1/system", (route) =>
      route.fulfill({ json: { architecture: "x86_64", gpu: "none", logical_cpus: 4, memory_bytes: null } })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } })
    );

    const bamPersonSlug = `gordon-mcdonald-${slugFor("person-bam")}`;
    const cramFileSlug = `gordon-hg38-cram-${slugFor("file-cram")}`;
    const gvcfPersonSlug = `helen-mcdonald-${slugFor("person-gvcf")}`;
    const gvcfFileSlug = `helen-g-vcf-gz-${slugFor("file-gvcf")}`;
    const kitPersonSlug = `pat-kit-${slugFor("person-kit")}`;

    // 1. BAM/CRAM person: Upload to YFull is on the person page's short list, and Generate dFASTA is on
    //    their Tasks page; both deep-link with the file preselected.
    await page.goto(`${url}/next/people/${bamPersonSlug}`);
    const main = page.getByRole("main");
    const yfullLink = main.getByRole("link", { name: "Upload to YFull", exact: true });
    await yfullLink.waitFor();
    assert.equal(await yfullLink.getAttribute("href"), `/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`);
    await assertMainFits(page);

    await main.getByRole("link", { name: "More tasks for Gordon McDonald", exact: true }).click();
    await page.waitForURL(new RegExp(`/next/tasks/${bamPersonSlug}$`));
    const dfastaLink = main.getByRole("link", { name: /^Generate dFASTA/ });
    assert.equal(await dfastaLink.getAttribute("href"), `/next/task/dfasta/${bamPersonSlug}/${cramFileSlug}`);
    await dfastaLink.click();
    await page.waitForURL(new RegExp(`/next/task/dfasta/${bamPersonSlug}/${cramFileSlug}$`));
    await main.getByRole("heading", { level: 1, name: "Generate dFASTA", exact: true }).waitFor();
    await main
      .getByRole("navigation", { name: "Choose what to do" })
      .getByRole("link", { name: "Generate dFASTA (diploid consensus FASTA, .dfna)", exact: true })
      .and(main.locator('[aria-current="page"]'))
      .waitFor();
    await main.getByRole("region", { name: "Source" }).getByText("gordon_hg38.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // 2. gVCF person's Tasks page offers Generate dFASTA (deep-linked) and NOT Upload to YFull.
    await page.goto(`${url}/next/tasks/${gvcfPersonSlug}`);
    const gvcfDfasta = main.getByRole("link", { name: /^Generate dFASTA/ });
    await gvcfDfasta.waitFor();
    assert.equal(await gvcfDfasta.getAttribute("href"), `/next/task/dfasta/${gvcfPersonSlug}/${gvcfFileSlug}`);
    assert.equal(await main.getByRole("link", { name: /^Upload to YFull/ }).count(), 0);

    await gvcfDfasta.click();
    await page.waitForURL(new RegExp(`/next/task/dfasta/${gvcfPersonSlug}/${gvcfFileSlug}$`));
    await main.getByRole("region", { name: "Source" }).getByText("helen.g.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

    // 3. A raw-data-only person's Tasks page offers neither, but does offer the raw data task.
    await page.goto(`${url}/next/tasks/${kitPersonSlug}`);
    await main.getByRole("heading", { name: "Tasks for Pat Kit", exact: true }).waitFor();
    await main.getByRole("link", { name: /^Work with raw data files/ }).waitFor();
    assert.equal(await main.getByRole("link", { name: /^Generate dFASTA/ }).count(), 0);
    assert.equal(await main.getByRole("link", { name: /^Upload to YFull/ }).count(), 0);
  }
);

test(
  "#2188: the Tasks page and search find Classic tasks, and YFull keeps its T2T preset with readiness and external link",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    let t2tState = "missing";
    const openedUrls = [];
    const estimateBodies = [];
    const startedJobs = [];

    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          version: "2188",
          people: [
            {
              id: "person-bam",
              name: "Gordon McDonald",
              files: [
                {
                  id: "file-cram",
                  name: "gordon_hg38.cram",
                  location: "/fixture/gordon_hg38.cram",
                  kind: "CRAM",
                  build: "GRCh38",
                  size_bytes: 20_000_000_000,
                  status: "ready",
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/api/next/references", (route) => route.fulfill({ json: mockInventory(t2tState) }));
    await page.route("**/api/docs/open", (route) => {
      openedUrls.push(route.request().postDataJSON()?.url);
      return route.fulfill({ json: { ok: true } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: catalogOps } }));
    await page.route("**/v1/ops/**", (route) => {
      const op = new URL(route.request().url()).pathname.slice(8);
      if (route.request().method() === "POST") {
        startedJobs.push({ op, params: route.request().postDataJSON() });
        return route.fulfill({ status: 202, json: { id: "yfull-job-1" } });
      }
      return route.fulfill({ json: catalogOps.find((item) => item.op === op) ?? catalogOps[0] });
    });
    await page.route("**/v1/system", (route) =>
      route.fulfill({ json: { architecture: "x86_64", gpu: "none", logical_cpus: 4, memory_bytes: null } })
    );
    await page.route("**/v1/estimate", (route) => {
      const body = route.request().postDataJSON();
      estimateBodies.push(body);
      if (body.op === "reads/extract" && body.params?.t2t && t2tState === "missing") {
        return route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              {
                code: "reference_unconfirmed",
                field: "ref",
                severity: "error",
                message: "T2T CHM13 v2.0 (chm13v2.0.fa.gz) is not installed.",
                path: body.params.input,
                repair_op: "ref/library",
                repair: {
                  op: "ref/library",
                  path: body.params.input,
                  params: { install: "T2Tv20" },
                  requires_consent: true,
                },
              },
            ],
            steps: [],
            uncertainty: [],
          },
        });
      }
      if (body.op === "reads/extract" && body.params?.t2t && t2tState === "missing-dict") {
        return route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              {
                code: "reference_metadata_unavailable",
                field: "ref",
                severity: "error",
                message: "T2T CHM13 v2.0 (chm13v2.0.fa.gz) is missing local sidecars: chm13v2.0.dict.",
                path: "/refs/genomes/chm13v2.0.fa.gz",
              },
            ],
            steps: [],
            uncertainty: [],
          },
        });
      }
      return route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } });
    });
    await page.route("**/v1/jobs/*", (route) =>
      route.fulfill({ json: { id: "yfull-job-1", op: "reads/extract", status: "queued" } })
    );
    await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));

    const bamPersonSlug = `gordon-mcdonald-${slugFor("person-bam")}`;
    const cramFileSlug = `gordon-hg38-cram-${slugFor("file-cram")}`;

    // 1. The Tasks page lists the Classic pages' tasks, its search knows Classic names, and it fits a phone.
    await page.goto(`${url}/next/tasks`);
    const main = page.getByRole("main");
    for (const name of ["Microarray files", "Generate dFASTA", "Upload to YFull", "Haplogroups and Ancestral Roots"]) {
      await main.getByRole("link", { name: new RegExp(`^${name}`) }).waitFor();
    }
    const taskSearch = main.getByRole("searchbox", { name: "Find a task" });
    await taskSearch.fill("yFull");
    await main.getByRole("link", { name: /^Upload to YFull/ }).waitFor();
    assert.equal(await main.getByRole("link", { name: /^Microarray files/ }).count(), 0);
    await taskSearch.fill("Generate dFASTA");
    await main.getByRole("link", { name: /^Generate dFASTA/ }).waitFor();
    await taskSearch.fill("");
    await assertMainFits(page);

    await page.setViewportSize({ width: 390, height: 844 });
    await settledBoundingBoxes(page, [page.getByRole("main")]);
    await assertMainFits(page);
    await page.setViewportSize({ width: 1440, height: 900 });
    await settledBoundingBoxes(page, [page.getByRole("main")]);

    // 2. Classic search aliases via Search palette.
    await page.getByRole("button", { name: "Search", exact: true }).click();
    const searchDialog = page.getByRole("dialog", { name: "Search people, files and tools" });
    const searchBox = searchDialog.getByRole("searchbox");
    await searchBox.fill("Generate Microarray files");
    await searchDialog.getByRole("link", { name: /Microarray files/ }).waitFor();
    await searchBox.fill("Pet FastQ");
    await searchDialog.getByRole("link", { name: /Dog or cat genome/ }).waitFor();
    await searchBox.fill("Reference Genomes");
    const refGenomesLink = searchDialog.getByRole("link", { name: /Reference genomes/ });
    await refGenomesLink.waitFor();
    assert.equal(await refGenomesLink.getAttribute("href"), "/next/references/genomes");
    await searchBox.fill("yFull");
    await searchDialog.getByRole("link", { name: /Upload to YFull/ }).click();
    await page.waitForURL(/\/next\/task\/yfull$/);

    // 3. YFull preset when T2T is NOT installed:
    //    - t2t toggle is ON, y_scope hidden
    //    - ReferenceReadiness says T2T is not installed and links /next/references/genomes?genome=T2Tv20
    //    - Preflight sends t2t: true + network: "off" and blocks Start with T2Tv20 download repair
    //    - External link makes zero network calls until clicked, then calls /api/docs/open with yfull.com/faq/
    await page.goto(`${url}/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`);
    const t2tSwitch = main.getByRole("checkbox", { name: "Align to T2T CHM13 v2.0 (YFull preset)", exact: true });
    await t2tSwitch.waitFor();
    assert.equal(await t2tSwitch.isChecked(), true);
    assert.equal(await main.getByText("Also associated contigs").count(), 0);
    await main
      .getByText(/<name>_Y_MT_T2T\.bam/)
      .first()
      .waitFor();

    const readiness = main.getByRole("region", { name: "Local reference data" });
    await readiness.getByText(/Not installed.*T2T CHM13 v2\.0/).waitFor();
    const reviewDownloadLink = readiness.getByRole("link", { name: "Review & download", exact: true });
    assert.equal(await reviewDownloadLink.getAttribute("href"), "/next/references/genomes?genome=T2Tv20");

    // Wait for auto-preflight to complete with t2t: true.
    const startButton = main
      .getByRole("region", { name: "Tool actions" })
      .getByRole("button", { name: "Generate YFull BAM", exact: true });
    const downloadRepair = main
      .getByRole("region", { name: "Tool actions" })
      .getByRole("link", { name: "Review reference download", exact: true });
    await downloadRepair.waitFor();
    assert.equal(await downloadRepair.getAttribute("href"), "/next/references/genomes?genome=T2Tv20");
    assert.equal(await startButton.isDisabled(), true);
    const lastEstimate = estimateBodies.at(-1);
    assert.equal(lastEstimate?.op, "reads/extract");
    assert.equal(lastEstimate?.params?.t2t, true);
    assert.equal(lastEstimate?.params?.network, "off");

    // External link only fires on click.
    assert.deepEqual(openedUrls, []);
    await main.getByRole("button", { name: "YFull upload instructions", exact: true }).click();
    assert.deepEqual(openedUrls, ["https://www.yfull.com/faq/"]);

    // Following the T2T download link lands on Reference genomes and focuses/highlights the T2Tv20 row.
    await reviewDownloadLink.click();
    await page.waitForURL(/\/next\/references\/genomes\?genome=T2Tv20$/);
    const genomesTable = main.getByRole("table", { name: "Reference genomes" });
    const requestedRow = genomesTable.locator("tr[data-requested]");
    await requestedRow.waitFor();
    assert.equal(await requestedRow.count(), 1);
    await requestedRow.getByText("T2T-CHM13 v2.0", { exact: true }).waitFor();
    await page.waitForFunction(() => document.activeElement?.matches("tr[data-requested]") ?? false);

    await page.goto(`${url}/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`);
    await t2tSwitch.waitFor();

    // Toggling off T2T exposes y_scope and stops sending t2t: true.
    await t2tSwitch.uncheck();
    await main.getByText("Also associated contigs", { exact: true }).waitFor();
    assert.equal(await main.getByRole("region", { name: "Local reference data" }).count(), 0);
    await t2tSwitch.check();

    // 4. When T2T has .fai/.gzi but is missing .dict, banner reports missing index files (not ready)
    //    and Start stays disabled to match preflight.
    t2tState = "missing-dict";
    await page.reload();
    await readiness.getByText("Installed locally, but its index files are missing.", { exact: true }).waitFor();
    assert.equal(await readiness.getByText(/ready for realignment/).count(), 0);
    assert.equal(
      await readiness.getByRole("link", { name: "Reference data", exact: true }).getAttribute("href"),
      "/next/references/genomes?genome=T2Tv20"
    );
    await main.getByRole("region", { name: "Tool actions" }).getByText("Blocked", { exact: true }).waitFor();
    assert.equal(await startButton.isDisabled(), true);

    // 5. When T2T IS installed with .fai, .gzi, and .dict, preflight passes and Start submits
    //    reads/extract with t2t: true.
    t2tState = "installed";
    await page.reload();
    await readiness.getByText("Installed locally — ready for realignment.", { exact: true }).waitFor();
    await startButton.waitFor();
    await page.waitForFunction(() => {
      const btn = document.querySelector('section[aria-label="Tool actions"] button[data-kind="primary"]');
      return Boolean(btn && !btn.disabled);
    });
    const submission = page.waitForRequest(
      (request) => request.method() === "POST" && request.url().includes("/v1/ops/reads/extract")
    );
    await startButton.click();
    await submission;
    assert.equal(startedJobs.length, 1);
    assert.equal(startedJobs[0].op, "reads/extract");
    assert.equal(startedJobs[0].params.region, "ymt");
    assert.equal(startedJobs[0].params.input, "/fixture/gordon_hg38.cram");
    assert.equal(startedJobs[0].params.t2t, true);
    assert.equal(startedJobs[0].params.network, "off");
  }
);
