import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "a".repeat(32);
const femaleId = "f".repeat(32);
const cramId = "b".repeat(64);
const femaleCramId = "c".repeat(64);
const cramPath = "/fixture/ada/ada.cram";
const femaleCramPath = "/fixture/grace/grace.cram";

function jobPath(id) {
  return `/next/jobs/${id.slice(0, 8)}`;
}

function decodeOrigin(header) {
  assert.ok(header, "Expected X-WGSE-Origin header");
  return JSON.parse(decodeURIComponent(header));
}

async function setupPersonPage(page, { people, getJobs, getSaved, onEstimate, onStart }) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-person-calc";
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
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({ json: { version: "v1", people: people(), unassigned: [], unlisted: [] } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: getJobs() } }));
  await page.route("**/v1/jobs?source=*", (route) => {
    const source = new URL(route.request().url()).searchParams.get("source");
    const matches = getSaved().filter((item) => item.source === source);
    return route.fulfill({ json: { jobs: matches.map(({ summary }) => summary) } });
  });
  await page.route(/\/v1\/jobs\/[^/?]+$/, (route) => {
    const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
    const saved = getSaved().find((item) => item.summary.id === id);
    if (saved) return route.fulfill({ json: { ...saved.summary, result: saved.result } });
    const live = getJobs().find((job) => job.id === id);
    if (live) return route.fulfill({ json: live });
    return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
  });
  await page.route(/\/v1\/jobs\/[^/?]+\/events$/, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
  );
  await page.route("**/v1/estimate", async (route) => {
    const body = route.request().postDataJSON();
    const res = onEstimate ? await onEstimate(body, route.request()) : { ready: true, diagnostics: [] };
    return route.fulfill({ status: res.status ?? 200, json: res.json ?? res });
  });
  await page.route(/\/v1\/ops\/.+$/, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const op = new URL(route.request().url()).pathname.replace(/^\/v1\/ops\//, "");
    const body = route.request().postDataJSON();
    const res = await onStart(op, body, route.request());
    return route.fulfill({ status: res.status ?? 202, json: res.json ?? res });
  });
}

test(
  "#2687: one-click Coverage, Lineage (Y-DNA/mtDNA), and Admixture launch inline from Person page and refresh on completion",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let measuredCoverage;
    let jobs = [];
    let saved = [];
    const started = [];

    const people = () => [
      {
        id: personId,
        name: "Gordon Sample",
        files: [
          {
            id: cramId,
            name: "ada.cram",
            location: cramPath,
            kind: "CRAM",
            size_bytes: 8_000_000_000,
            status: "ready",
            build: "GRCh38",
            ref: "hs38",
            sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: false },
            ...(measuredCoverage ? { coverage: measuredCoverage } : {}),
          },
        ],
      },
    ];

    await setupPersonPage(page, {
      people,
      getJobs: () => jobs,
      getSaved: () => saved,
      onEstimate: () => ({
        ready: true,
        diagnostics: [],
        steps: [],
        output_bytes: null,
        temp_bytes: null,
        memory_bytes: null,
        download_bytes: null,
        uncertainty: [],
      }),
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `job-${started.length + 1}`;
        started.push({ op, body, id, origin: decodeOrigin(request.headers()["x-wgse-origin"]) });
        jobs = [
          ...jobs,
          {
            id,
            op,
            status: "running",
            created: "2026-12-13T10:00:00Z",
            started: "2026-12-13T10:00:01Z",
            inputs: { paths: [body.input] },
            progress:
              op === "info/calculate-coverage"
                ? { stage: "coverage", fraction: 0.42, fraction_scope: "job" }
                : undefined,
          },
        ];
        return { status: 202, json: { id } };
      },
    });

    const personUrl = `${url}/next/people/${slugFor(personId)}`;
    await page.goto(personUrl);
    await page.getByRole("heading", { level: 1, name: "Gordon Sample" }).waitFor();
    const initialPath = new URL(page.url()).pathname;
    assert.match(initialPath, new RegExp(`^/next/people/(?:gordon-sample-)?${slugFor(personId)}$`));

    // 1. Coverage card: one-click Calculate coverage + secondary Options… link
    const coverage = page.getByRole("region", { name: "Coverage", exact: true });
    const calcCoverageBtn = coverage.getByRole("button", { name: "Calculate coverage", exact: true });
    const coverageOptions = coverage.getByRole("link", { name: "Options…", exact: true });
    await calcCoverageBtn.waitFor();
    assert.match(await coverageOptions.getAttribute("href"), /\/next\/task\/check\/.+\?tool=coverage$/);

    await calcCoverageBtn.click();
    assert.equal(new URL(page.url()).pathname, initialPath);
    await coverage.getByText("Calculating… 42%", { exact: true }).waitFor();
    assert.equal(await calcCoverageBtn.isDisabled(), true);
    const covStart = started.find((entry) => entry.op === "info/calculate-coverage");
    assert.ok(covStart, "Expected info/calculate-coverage POST");
    assert.deepEqual(covStart.body, { input: cramPath });
    assert.deepEqual(covStart.origin, { surface: "person", people: ["Gordon Sample"] });
    assert.equal(
      await coverage.getByRole("link", { name: "View job", exact: true }).getAttribute("href"),
      jobPath(covStart.id)
    );

    // #2286 invariant: sidebar must not show a duplicate progress bar for the claimed running job.
    const sidebarProgressCount = await page.locator(".sidebar progress").count();
    assert.equal(sidebarProgressCount, 0);

    // 2. Lineage card: one-click Find Y-DNA and Find mtDNA + preserved Lineage details link
    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await ancestryRegion.getByRole("link", { name: "Lineage details", exact: true }).waitFor();
    const findY = ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true });
    const findMt = ancestryRegion.getByRole("button", { name: "Find mtDNA", exact: true });
    await findY.waitFor();
    await findMt.waitFor();

    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/lineage/y") && response.request().method() === "POST"
      ),
      findY.click(),
    ]);
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/lineage/mt") && response.request().method() === "POST"
      ),
      findMt.click(),
    ]);
    assert.equal(new URL(page.url()).pathname, initialPath);

    const yStart = started.find((entry) => entry.op === "lineage/y");
    const mtStart = started.find((entry) => entry.op === "lineage/mt");
    assert.ok(yStart, "Expected lineage/y POST");
    assert.ok(mtStart, "Expected lineage/mt POST");
    assert.deepEqual(yStart.body, { input: cramPath, download: false, network: "off" });
    assert.deepEqual(mtStart.body, { input: cramPath, download: false, network: "off" });
    assert.deepEqual(yStart.origin, { surface: "person", people: ["Gordon Sample"] });
    assert.deepEqual(mtStart.origin, { surface: "person", people: ["Gordon Sample"] });
    await ancestryRegion.locator(`a[href="${jobPath(yStart.id)}"]`).waitFor();
    await ancestryRegion.locator(`a[href="${jobPath(mtStart.id)}"]`).waitFor();

    // 3. Ancestral Roots (Admixture) card: one-click Estimate Mixture + Options… link
    const estimateBtn = ancestryRegion.getByRole("button", { name: "Estimate Mixture", exact: true });
    const admixtureOptions = ancestryRegion.getByRole("link", { name: "Options…", exact: true });
    await estimateBtn.waitFor();
    assert.match(await admixtureOptions.getAttribute("href"), /\/next\/task\/haplogroups\//);

    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/ancestry/admixture") && response.request().method() === "POST"
      ),
      estimateBtn.click(),
    ]);
    assert.equal(new URL(page.url()).pathname, initialPath);
    assert.equal(await estimateBtn.isDisabled(), true);
    const mixStart = started.find((entry) => entry.op === "ancestry/admixture");
    assert.ok(mixStart, "Expected ancestry/admixture POST");
    assert.deepEqual(mixStart.body, { input: cramPath, download: false, network: "off" });
    assert.deepEqual(mixStart.origin, { surface: "person", people: ["Gordon Sample"] });
    await ancestryRegion.locator(`a[href="${jobPath(mixStart.id)}"]`).waitFor();

    // Verify zero horizontal overflow at both desktop (1440px) and mobile (390px) while running.
    await assertMainFits(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
    await page.setViewportSize({ width: 1440, height: 900 });

    // 4. Complete all 4 jobs and verify library + saved ancestry/lineage results refresh automatically.
    measuredCoverage = {
      job_id: covStart.id,
      scope: "whole_file",
      sampled: false,
      mean_depth: 31.4,
      mapped_pct: 99.1,
      chromosomes: [{ name: "chr1", depth: 31.4 }],
    };
    saved = [
      {
        source: cramPath,
        summary: { id: yStart.id, op: "lineage/y", status: "succeeded", finished: "2026-12-13T10:01:00Z" },
        result: { metrics: { haplogroup: "R-M269" }, details: { tree: { name: "YFull", version: "12.0" } } },
      },
      {
        source: cramPath,
        summary: { id: mtStart.id, op: "lineage/mt", status: "succeeded", finished: "2026-12-13T10:01:01Z" },
        result: { metrics: { haplogroup: "H1a1" } },
      },
      {
        source: cramPath,
        summary: { id: mixStart.id, op: "ancestry/admixture", status: "succeeded", finished: "2026-12-13T10:01:02Z" },
        result: { metrics: { ancestry_k7_european: 0.78, ancestry_k7_middle_eastern: 0.22 } },
      },
    ];
    jobs = jobs.map((job) => ({ ...job, status: "succeeded", finished: "2026-12-13T10:01:05Z" }));

    // Trigger window focus so JobsStore reconciles immediately instead of waiting for the 5s poll timer.
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));

    await coverage.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
    await coverage.getByRole("link", { name: "Options…", exact: true }).waitFor();
    assert.equal(
      await coverage.getByRole("link", { name: "View saved result", exact: true }).getAttribute("href"),
      jobPath(covStart.id)
    );
    await ancestryRegion.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
    await ancestryRegion.getByText("H1a1", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
    await ancestryRegion.getByRole("list", { name: "Largest reported components" }).waitFor();
    await ancestryRegion.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
    await assertMainFits(page);
  }
);

test(
  "#2687: missing ancestry reference data shows inline error with Reference data and Options… links, and female sample omits Find Y-DNA",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    const startedOps = [];
    await setupPersonPage(page, {
      people: () => [
        {
          id: femaleId,
          name: "Grace Sample",
          files: [
            {
              id: femaleCramId,
              name: "grace.cram",
              location: femaleCramPath,
              kind: "CRAM",
              size_bytes: 8_000_000_000,
              status: "ready",
              build: "GRCh38",
              sex_evidence: { value: "Female", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => [],
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "ancestry/admixture") {
          return {
            ready: false,
            diagnostics: [
              {
                code: "analysis_data_missing",
                severity: "error",
                message: "Missing local analysis data: HGDP+1KG ancestry reference.",
                download: { kind: "analysis", id: "ancestry/admixture", label: "HGDP+1KG ancestry reference" },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op) => {
        startedOps.push(op);
        return { status: 202, json: { id: "unexpected-job" } };
      },
    });

    await page.goto(`${url}/next/people/${slugFor(femaleId)}`);
    await page.getByRole("heading", { level: 1, name: "Grace Sample" }).waitFor();

    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await ancestryRegion.getByRole("button", { name: "Find mtDNA", exact: true }).waitFor();
    assert.equal(await ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).count(), 0);

    await ancestryRegion.getByRole("button", { name: "Estimate Mixture", exact: true }).click();
    const alert = ancestryRegion.getByRole("alert");
    await alert.waitFor();
    assert.equal(
      startedOps.length,
      0,
      "Must not submit ancestry/admixture when preflight reports missing reference data"
    );
    assert.equal(
      await alert.getByRole("link", { name: "Reference data", exact: true }).getAttribute("href"),
      "/next/references/data"
    );
    assert.match(
      await alert.getByRole("link", { name: "Options…", exact: true }).getAttribute("href"),
      /\/next\/task\/haplogroups\//
    );
    await assertMainFits(page);
  }
);
