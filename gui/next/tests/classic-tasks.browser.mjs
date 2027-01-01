import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withPage(browser, options, fn) {
  const page = await browser.newPage(options);
  try {
    return await fn(page);
  } finally {
    await page.close();
  }
}

async function triggerDebouncedEstimate(
  page,
  url,
  trigger = async () => undefined,
  { matchRequest = () => true, waitForReady = async () => undefined, expectedDelayMs = 400 } = {}
) {
  const origin = new URL(url).origin;
  const maxBudgetMs = expectedDelayMs + Math.min(1_000, expectedDelayMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedDelayMs / 2)));
  const isMatch = (request) => {
    const target = new URL(request.url());
    return (
      target.origin === origin &&
      target.pathname === "/v1/estimate" &&
      request.method() === "POST" &&
      matchRequest(request)
    );
  };
  let startedRequest = null;
  const onRequest = (request) => {
    if (!startedRequest && isMatch(request)) startedRequest = request;
  };
  page.on("request", onRequest);
  let paused = false;
  try {
    let startTime;
    const pauseDeadline = Date.now() + 5_000;
    for (let leadMs = 10; ;) {
      const attemptStarted = Date.now();
      const now = await page.evaluate(() => Date.now());
      try {
        startTime = now + leadMs;
        await page.clock.pauseAt(startTime);
        paused = true;
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error)) || Date.now() >= pauseDeadline) throw error;
        leadMs = Math.max(leadMs * 2, (Date.now() - attemptStarted) * 2);
      }
    }
    await trigger();
    await waitForReady();
    await page.evaluate(
      () => new Promise((resolve) => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve)))
    );
    const deadlineTime = startTime + maxBudgetMs;
    let currentTime = startTime;
    while (!startedRequest && currentTime < deadlineTime) {
      const step = Math.min(tickMs, deadlineTime - currentTime);
      await page.clock.fastForward(step);
      currentTime += step;
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (startedRequest) break;
    }
    if (!startedRequest) {
      startedRequest = await page.waitForRequest(isMatch, { timeout: 150 }).catch(() => null);
    }
    assert.ok(startedRequest, `Expected /v1/estimate to start within ${maxBudgetMs}ms of fake time`);
    await page.clock.resume();
    paused = false;
    const settled = await startedRequest.response();
    assert.ok(settled, "Expected response for /v1/estimate");
    await settled.finished();
    return { request: startedRequest, response: settled };
  } finally {
    if (paused) await page.clock.resume().catch(() => undefined);
    page.off("request", onRequest);
  }
}

const path = { type: "string", format: "path" };
const text = { type: "string" };
const toggle = { type: "boolean", default: false };
const enumField = (...values) => ({ type: "string", enum: values });

const yfullOp = {
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op: "reads/extract",
  kind: "job",
  params: {
    required: ["input"],
    properties: {
      input: path,
      ref: path,
      outdir: path,
      region: text,
      literal_region: text,
      gene: text,
      fastq: toggle,
      poz: toggle,
      t2t: toggle,
      y_scope: { ...enumField("primary", "associated"), default: "primary" },
      network: text,
      download: toggle,
    },
  },
};

const cfastaOp = {
  summary: "Fixture operation",
  certification: "Tested",
  command: "fixture",
  op: "consensus/cfasta",
  kind: "job",
  params: {
    required: ["input"],
    properties: {
      input: path,
      ref: path,
      outdir: path,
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
  cfastaOp,
  { op: "consensus/to-gvcf", kind: "job", params: { required: ["input"], properties: { input: path } } },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "consensus/to-gvcf",
    kind: "job",
    params: { required: ["input"], properties: { input: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "consensus/compare",
    kind: "job",
    params: { required: ["input", "input2"], properties: { input: path, input2: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "consensus/phase",
    kind: "job",
    params: { required: ["input"], properties: { input: path, mother: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "microarray/make",
    kind: "job",
    params: { required: ["input"], properties: { input: path, formats: text } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "lineage/y",
    kind: "job",
    params: { required: ["input"], properties: { input: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "lineage/mt",
    kind: "job",
    params: { required: ["input"], properties: { input: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "ancestry/admixture",
    kind: "job",
    params: { required: ["input"], properties: { input: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/realign",
    kind: "job",
    params: { required: ["input"], properties: { input: path } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "reads/align",
    kind: "job",
    params: { required: ["r1"], properties: { r1: path, species: { type: "string", enum: ["human", "dog", "cat"] } } },
  },
  {
    summary: "Fixture operation",
    certification: "Tested",
    command: "fixture",
    op: "workflow/run",
    kind: "job",
    params: { properties: { input: path } },
  },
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
  "#2188: Person page and person Tasks page offer Generate cFASTA and YFull for suitable files, deep-linked with the file",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);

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

    const setupRoutes = async (page) => {
      page.setDefaultTimeout(12_000);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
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
    };

    const bamPersonSlug = `gordon-mcdonald-${slugFor("person-bam")}`;
    const cramFileSlug = `gordon-hg38-cram-${slugFor("file-cram")}`;
    const gvcfPersonSlug = `helen-mcdonald-${slugFor("person-gvcf")}`;
    const gvcfFileSlug = `helen-g-vcf-gz-${slugFor("file-gvcf")}`;
    const kitPersonSlug = `pat-kit-${slugFor("person-kit")}`;

    await runConcurrent([
      // 1. BAM/CRAM person: Upload to YFull is on the person page's short list, and Generate cFASTA is on
      //    their Tasks page; both deep-link with the file preselected.
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        await setupRoutes(page);
        await page.goto(`${url}/next/people/${bamPersonSlug}`);
        const main = page.getByRole("main");
        const yfullLink = main.getByRole("link", { name: "Upload to YFull", exact: true });
        await yfullLink.waitFor();
        assert.equal(await yfullLink.getAttribute("href"), `/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`);
        await assertMainFits(page);

        await main.getByRole("link", { name: "More tasks for Gordon McDonald", exact: true }).click();
        await page.waitForURL(new RegExp(`/next/tasks/${bamPersonSlug}$`));
        const cfastaLink = main.getByRole("link", { name: /^Generate cFASTA/ });
        assert.equal(await cfastaLink.getAttribute("href"), `/next/task/cfasta/${bamPersonSlug}/${cramFileSlug}`);
        await cfastaLink.click();
        await page.waitForURL(new RegExp(`/next/task/cfasta/${bamPersonSlug}/${cramFileSlug}$`));
        await main.getByRole("heading", { level: 1, name: "Generate cFASTA", exact: true }).waitFor();
        await main
          .getByRole("region", { name: "Source file" })
          .getByText("gordon_hg38.cram", { exact: true }) // locator-guard: dynamic — fixture filename
          .waitFor();
      }),
      // 2 & 3. gVCF person and raw-data-only person Tasks pages.
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        await setupRoutes(page);
        const main = page.getByRole("main");
        await page.goto(`${url}/next/tasks/${gvcfPersonSlug}`);
        const gvcfCfasta = main.getByRole("link", { name: /^Generate cFASTA/ });
        await gvcfCfasta.waitFor();
        assert.equal(await gvcfCfasta.getAttribute("href"), `/next/task/cfasta/${gvcfPersonSlug}/${gvcfFileSlug}`);
        assert.equal(await main.getByRole("link", { name: /^Upload to YFull/ }).count(), 0);

        await gvcfCfasta.click();
        await page.waitForURL(new RegExp(`/next/task/cfasta/${gvcfPersonSlug}/${gvcfFileSlug}$`));
        await main.getByRole("region", { name: "Source file" }).getByText("helen.g.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

        await page.goto(`${url}/next/tasks/${kitPersonSlug}`);
        await main.getByRole("heading", { name: "Tasks for Pat Kit", exact: true }).waitFor();
        await main.getByRole("link", { name: /^Work with raw data files/ }).waitFor();
        assert.equal(await main.getByRole("link", { name: /^Generate cFASTA/ }).count(), 0);
        assert.equal(await main.getByRole("link", { name: /^Upload to YFull/ }).count(), 0);
      }),
    ]);
  }
);

test(
  "#2188: the Tasks page and search find Classic tasks, and YFull keeps its T2T preset with readiness and external link",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);

    const bamPersonSlug = `gordon-mcdonald-${slugFor("person-bam")}`;
    const cramFileSlug = `gordon-hg38-cram-${slugFor("file-cram")}`;
    const unrelatedExtract = {
      id: "mt-job-1",
      op: "reads/extract",
      recipe_selector: "mt",
      status: "succeeded",
      result: { outputs: [{ path: "/fixture/gordon_hg38_mtDNA.bam" }] },
    };
    const savedYfull = {
      id: "yfull-job-1",
      op: "reads/extract",
      recipe_selector: "ymt",
      status: "succeeded",
      result: { outputs: [{ path: "/fixture/gordon_hg38_Y_MT_T2T.bam" }] },
    };

    const submissionRecorded = Promise.withResolvers();
    const attachYfullRoutes = async (page, { getT2tState, openedUrls, estimateBodies, startedJobs }) => {
      page.setDefaultTimeout(12_000);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
      });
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
      await page.route("**/api/next/references", (route) => route.fulfill({ json: mockInventory(getT2tState()) }));
      await page.route("**/api/docs/open", (route) => {
        openedUrls.push(route.request().postDataJSON()?.url);
        return route.fulfill({ json: { ok: true } });
      });
      await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: catalogOps } }));
      await page.route("**/v1/ops/**", (route) => {
        const op = new URL(route.request().url()).pathname.slice(8);
        if (route.request().method() === "POST") {
          startedJobs.push({ op, params: route.request().postDataJSON() });
          submissionRecorded.resolve();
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
        const state = getT2tState();
        if (body.op === "reads/extract" && body.params?.t2t && state === "missing") {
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
                  repair_op: "ref/get",
                  repair: {
                    op: "ref/get",
                    path: body.params.input,
                    params: { genome: "T2Tv20" },
                    requires_consent: true,
                  },
                },
              ],
              steps: [],
              uncertainty: [],
            },
          });
        }
        if (body.op === "reads/extract" && body.params?.t2t && state === "missing-dict") {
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
      await page.route("**/v1/jobs?source=*", (route) =>
        route.fulfill({
          json: {
            jobs:
              new URL(route.request().url()).searchParams.get("source") === "/fixture/gordon_hg38.cram"
                ? startedJobs.length
                  ? [unrelatedExtract, savedYfull]
                  : [unrelatedExtract]
                : [],
          },
        })
      );
      await page.route("**/v1/jobs/mt-job-1", (route) => route.fulfill({ json: unrelatedExtract }));
      await page.route("**/v1/jobs/yfull-job-1", (route) => route.fulfill({ json: savedYfull }));
      await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
    };

    await runConcurrent([
      // 1 & 2. The Tasks page lists the Classic pages' tasks, its search knows Classic names, fits a phone, and Search palette finds aliases.
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        const openedUrls = [];
        const estimateBodies = [];
        const startedJobs = [];
        await attachYfullRoutes(page, { getT2tState: () => "missing", openedUrls, estimateBodies, startedJobs });
        await page.goto(`${url}/next/tasks`);
        const main = page.getByRole("main");
        for (const name of [
          "Make microarray files",
          "Generate cFASTA",
          "Upload to YFull",
          "Haplogroups and Ancestral Roots",
        ]) {
          await main.getByRole("link", { name: new RegExp(`^${name}`) }).waitFor();
        }
        const taskSearch = main.getByRole("searchbox", { name: "Find a task" });
        await taskSearch.fill("yFull");
        await main.getByRole("link", { name: /^Upload to YFull/ }).waitFor();
        assert.equal(await main.getByRole("link", { name: /^Make microarray files/ }).count(), 0);
        await taskSearch.fill("Generate cFASTA");
        await main.getByRole("link", { name: /^Generate cFASTA/ }).waitFor();
        await taskSearch.fill("");
        await assertMainFits(page);

        await page.setViewportSize({ width: 390, height: 844 });
        await settledBoundingBoxes(page, [page.getByRole("main")]);
        await assertMainFits(page);
        await page.setViewportSize({ width: 1440, height: 900 });
        await settledBoundingBoxes(page, [page.getByRole("main")]);

        await page.getByRole("button", { name: "Search", exact: true }).click();
        const searchDialog = page.getByRole("dialog", { name: "Search people, files and tools" });
        const searchBox = searchDialog.getByRole("searchbox");
        await searchBox.fill("Generate Microarray files");
        await searchDialog.getByRole("link", { name: /^Make microarray files/ }).waitFor();
        await searchBox.fill("Pet FastQ");
        await searchDialog.getByRole("link", { name: /Dog or cat genome/ }).waitFor();
        await searchBox.fill("Reference Genomes");
        const refGenomesLink = searchDialog.getByRole("link", { name: /Reference genomes/ });
        await refGenomesLink.waitFor();
        assert.equal(await refGenomesLink.getAttribute("href"), "/next/references/genomes");
        await searchBox.fill("yFull");
        await searchDialog.getByRole("link", { name: /Upload to YFull/ }).click();
        await page.waitForURL(/\/next\/task\/yfull$/);
        // Before a source is chosen, YFull keeps the generic <name>_Y_MT_T2T.bam placeholder.
        await main
          .getByText(/<name>_Y_MT_T2T\.bam/)
          .first()
          .waitFor();
        assert.deepEqual(openedUrls, []);
        assert.deepEqual(startedJobs, []);
      }),
      // 3. YFull preset when T2T is NOT installed + T2T toggle + download link.
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        const openedUrls = [];
        const estimateBodies = [];
        const startedJobs = [];
        await attachYfullRoutes(page, { getT2tState: () => "missing", openedUrls, estimateBodies, startedJobs });
        await page.clock.install();
        const main = page.getByRole("main");
        const allOptions = main.getByText("All options", { exact: true });
        await triggerDebouncedEstimate(
          page,
          url,
          () => page.goto(`${url}/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`),
          { waitForReady: () => allOptions.waitFor() }
        );
        const t2tSwitch = main.getByRole("checkbox", { name: "Align to T2T CHM13 v2.0 (YFull preset)", exact: true });
        assert.equal(await t2tSwitch.isVisible(), false);
        await allOptions.click();
        await t2tSwitch.waitFor();
        assert.equal(await t2tSwitch.isChecked(), true);
        assert.equal(await main.getByText("Also associated contigs").count(), 0);
        assert.equal(await main.getByRole("textbox", { name: "Region", exact: true }).count(), 0);
        assert.equal(await main.getByRole("textbox", { name: "Gene", exact: true }).count(), 0);
        assert.equal(await main.getByRole("link", { name: "View saved result", exact: true }).count(), 0);
        await main
          .getByRole("region", { name: "Generate YFull BAM" })
          .getByText("YFull upload BAM (gordon_hg38_Y_MT_T2T.bam)", { exact: true }) // locator-guard: dynamic — resolved fixture output filename
          .waitFor();
        await main
          .getByText(/gordon_hg38_Y_MT_T2T\.bam/)
          .first()
          .waitFor();
        assert.equal(await main.getByText(/<name>_Y_MT_T2T\.bam/).count(), 0);

        const readiness = main.getByRole("region", { name: "Reference data" });
        await readiness.getByText(/Not installed.*T2T CHM13 v2\.0/).waitFor();
        const reviewDownloadLink = readiness.getByRole("link", { name: "Review & download", exact: true });
        assert.equal(await reviewDownloadLink.getAttribute("href"), "/next/references/genomes?genome=T2Tv20");

        // Auto-preflight completed with t2t: true.
        const startButton = main
          .getByRole("region", { name: "Generate YFull BAM" })
          .getByRole("button", { name: "Generate YFull BAM", exact: true });
        const downloadRepair = main.getByRole("link", { name: "Review reference download", exact: true });
        await downloadRepair.waitFor();
        assert.equal(await downloadRepair.getAttribute("href"), "/next/references/genomes?genome=T2Tv20");
        assert.equal(await startButton.isDisabled(), true);
        const lastEstimate = estimateBodies.at(-1);
        assert.equal(lastEstimate?.op, "reads/extract");
        assert.equal(lastEstimate?.params?.region, "ymt");
        assert.equal(lastEstimate?.params?.t2t, true);
        assert.equal(lastEstimate?.params?.network, "off");

        // External link only fires on click.
        assert.deepEqual(openedUrls, []);
        const docsOpen = page.waitForResponse(
          (res) => new URL(res.url()).origin === new URL(url).origin && new URL(res.url()).pathname === "/api/docs/open"
        );
        void docsOpen.catch(() => undefined);
        await main.getByRole("button", { name: "YFull upload instructions", exact: true }).click();
        await docsOpen;
        assert.deepEqual(openedUrls, ["https://www.yfull.com/faq/"]);

        // Toggling off T2T exposes y_scope, updates both description and footer to the non-T2T filename, and stops sending t2t: true.
        await t2tSwitch.uncheck();
        await main.getByText("Also associated contigs", { exact: true }).waitFor();
        await main
          .getByRole("region", { name: "Generate YFull BAM" })
          .getByText("Y and mtDNA BAM (gordon_hg38_Y_MT.bam)", { exact: true }) // locator-guard: dynamic — resolved fixture output filename
          .waitFor();
        await main
          .getByText(
            "Extracts Y and mtDNA reads on the current genome build (gordon_hg38_Y_MT.bam) from any BAM or CRAM without realigning to T2T.",
            { exact: true }
          ) // locator-guard: dynamic — resolved fixture output filename
          .waitFor();
        assert.equal(await main.getByText(/realigned to T2T first/).count(), 0);
        await main.getByText("Also associated contigs", { exact: true }).click();
        await main
          .getByRole("region", { name: "Generate YFull BAM" })
          .getByText("Y and mtDNA BAM (gordon_hg38_Y_MT_associated.bam)", { exact: true }) // locator-guard: dynamic — resolved fixture output filename
          .waitFor();
        await main
          .getByText(
            "Extracts Y and mtDNA reads on the current genome build (gordon_hg38_Y_MT_associated.bam) from any BAM or CRAM without realigning to T2T.",
            { exact: true }
          ) // locator-guard: dynamic — resolved fixture output filename
          .waitFor();
        assert.equal(await main.getByRole("region", { name: "Reference data" }).count(), 0);
        await t2tSwitch.check();
        await allOptions.click();

        // Following the T2T download link lands on Reference genomes and focuses/highlights the T2Tv20 row.
        await reviewDownloadLink.click();
        await page.waitForURL(/\/next\/references\/genomes\?genome=T2Tv20$/);
        const genomesTable = main.getByRole("table", { name: "Reference genomes" });
        const requestedRow = genomesTable.locator("tr[data-requested]");
        await requestedRow.waitFor();
        assert.equal(await requestedRow.count(), 1);
        await requestedRow.getByText("T2T-CHM13 v2.0", { exact: true }).waitFor();
        await page.waitForFunction(() => document.activeElement?.matches("tr[data-requested]") ?? false);
        assert.deepEqual(startedJobs, []);
      }),
      // 4 & 5. T2T missing-dict and installed states + job submission & saved result reload.
      withPage(browser, { viewport: { width: 1440, height: 900 } }, async (page) => {
        let t2tState = "missing-dict";
        const openedUrls = [];
        const estimateBodies = [];
        const startedJobs = [];
        await attachYfullRoutes(page, { getT2tState: () => t2tState, openedUrls, estimateBodies, startedJobs });
        await page.clock.install();
        const main = page.getByRole("main");
        const readiness = main.getByRole("region", { name: "Reference data" });
        const startButton = main
          .getByRole("region", { name: "Generate YFull BAM" })
          .getByRole("button", { name: "Generate YFull BAM", exact: true });

        await triggerDebouncedEstimate(
          page,
          url,
          () => page.goto(`${url}/next/task/yfull/${bamPersonSlug}/${cramFileSlug}`),
          {
            waitForReady: () =>
              readiness.getByText("Installed, but its index files are missing.", { exact: true }).waitFor(),
          }
        );
        assert.equal(await readiness.getByText(/ready for realignment/).count(), 0);
        assert.equal(
          await readiness.getByRole("link", { name: "Reference data", exact: true }).getAttribute("href"),
          "/next/references/genomes?genome=T2Tv20"
        );
        await main.getByRole("list", { name: "Check results" }).waitFor();
        assert.equal(await startButton.isDisabled(), true);
        assert.deepEqual(startedJobs, []);

        t2tState = "installed";
        await triggerDebouncedEstimate(page, url, () => page.reload(), {
          waitForReady: () => readiness.getByText("Installed — ready for realignment.", { exact: true }).waitFor(),
        });
        const submission = page.waitForRequest(
          (request) => request.method() === "POST" && request.url().includes("/v1/ops/reads/extract")
        );
        void submission.catch(() => undefined);
        await startButton.click();
        await submission;
        await submissionRecorded.promise;
        assert.equal(startedJobs.length, 1);
        assert.equal(startedJobs[0].op, "reads/extract");
        assert.equal(startedJobs[0].params.region, "ymt");
        assert.equal(startedJobs[0].params.input, "/fixture/gordon_hg38.cram");
        assert.equal(startedJobs[0].params.t2t, true);
        assert.equal(startedJobs[0].params.network, "off");
        assert.equal(Object.hasOwn(startedJobs[0].params, "outdir"), false);
        assert.deepEqual(startedJobs[0].params, estimateBodies.at(-1)?.params);
        await page.reload();
        const savedLink = main.getByRole("link", { name: "View saved result", exact: true });
        await savedLink.waitFor();
        assert.equal(await savedLink.getAttribute("href"), "/next/jobs/yfull-job-1");
        await main.getByText("gordon_hg38_Y_MT_T2T.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture output name
        assert.deepEqual(openedUrls, []);
      }),
    ]);
  }
);

test(
  "#2301: single-source cFASTA uses one action, retains All options edits, and reloads saved results",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    page.setDefaultTimeout(12_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.clock.install();
    const source = "/fixture/helen.gvcf.gz";
    const savedId = "saved-export";
    const savedOp = "consensus/cfasta";
    let started = false;
    const saved = () => ({
      id: savedId,
      op: savedOp,
      status: "succeeded",
      result: { outputs: [{ path: "/fixture/helen.cfa" }] },
    });
    const estimates = [];
    const submissions = [];
    await page.route("**/v1/estimate", (route) => {
      estimates.push(route.request().postDataJSON().params);
      return route.fulfill({ json: { ready: true, diagnostics: [], steps: [], uncertainty: [] } });
    });
    await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: catalogOps } }));
    await page.route("**/v1/ops/**", (route) => {
      const op = new URL(route.request().url()).pathname.slice(8);
      if (route.request().method() === "POST") {
        submissions.push({ op, params: route.request().postDataJSON() });
        started = true;
        return route.fulfill({ status: 202, json: { id: savedId } });
      }
      const schema = catalogOps.find((item) => item.op === op);
      return schema ? route.fulfill({ json: schema }) : route.fulfill({ status: 404 });
    });
    await page.route("**/v1/jobs?source=*", (route) =>
      route.fulfill({
        json: {
          jobs: started && new URL(route.request().url()).searchParams.get("source") === source ? [saved()] : [],
        },
      })
    );
    await page.route(`**/v1/jobs/${savedId}`, (route) => route.fulfill({ json: saved() }));
    const openTask = async () => {
      await page.goto(`${url}/next/task/cfasta?op=consensus%2Fcfasta`);
      await page.getByRole("textbox", { name: "Source file", exact: true }).fill(source);
    };
    await openTask();
    const main = page.getByRole("main");
    const action = main.getByRole("button", { name: "Generate cFASTA", exact: true });
    const options = main.getByText("All options", { exact: true });
    const region = main.getByRole("textbox", { name: "Region", exact: true });
    assert.equal(await region.isVisible(), false);
    await options.click();
    const folder = main.getByRole("textbox", { name: "Output folder", exact: true });
    assert.equal(await folder.inputValue(), "");
    await triggerDebouncedEstimate(page, url, () => region.fill("chr20"));
    assert.equal(await main.getByRole("textbox", { name: "Source file", exact: true }).count(), 1);
    assert.equal(await action.count(), 1);
    await assertMainFits(page);
    await options.click();
    await action.click();
    await main.getByRole("link", { name: "View job", exact: true }).waitFor();
    const expected = { input: source, network: "off", region: "chr20" };
    assert.deepEqual(submissions, [{ op: savedOp, params: expected }]);
    assert.deepEqual(estimates.at(-1), expected);

    await openTask();
    const result = main.getByRole("link", { name: "View saved result", exact: true });
    await result.waitFor();
    assert.match(await result.getAttribute("href"), /^\/next\/jobs\//);
    await main.getByText("helen.cfa", { exact: true }).waitFor(); // locator-guard: dynamic — fixture output name

    await main.getByRole("button", { name: "Related tools", exact: true }).click();
    const decode = main.getByRole("link", { name: "Decode to gVCF", exact: true });
    assert.equal(await decode.getAttribute("href"), "/next/task/cfasta?tool=consensus-fasta&op=consensus%2Fto-gvcf");
    const compare = main.getByRole("link", { name: "Compare cFASTA files", exact: true });
    const phase = main.getByRole("link", { name: "Trio-phase cFASTA (.cfa)", exact: true });
    assert.equal(await compare.getAttribute("href"), "/next/task/cfasta?tool=cfasta-compare");
    assert.equal(await phase.getAttribute("href"), "/next/task/cfasta?tool=cfasta-phase");
    await compare.click();
    await main.getByText("Show fewer options", { exact: true }).waitFor();
  }
);
