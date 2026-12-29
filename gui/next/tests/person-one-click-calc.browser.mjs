import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "a".repeat(32);
const femaleId = "f".repeat(32);
const cramId = "b".repeat(64);
const femaleCramId = "c".repeat(64);
const cramPath = "/fixture/ada/ada.cram";
const femaleCramPath = "/fixture/grace/grace.cram";

let sharedUrl;
let sharedBrowser;

function jobPath(id) {
  return `/next/jobs/${id.slice(0, 8)}`;
}

function decodeOrigin(header) {
  assert.ok(header, "Expected X-WGSE-Origin header");
  return JSON.parse(decodeURIComponent(header));
}

async function waitForPostResponse(page, url, pathname, trigger) {
  const origin = new URL(url).origin;
  const response = page.waitForResponse((candidate) => {
    const parsed = new URL(candidate.url());
    return parsed.origin === origin && parsed.pathname === pathname && candidate.request().method() === "POST";
  });
  void response.catch(() => undefined);
  await trigger();
  const settled = await response;
  await settled.finished();
  return settled;
}

async function awaitClockedSequence(page, url, trigger, steps) {
  const origin = new URL(url).origin;
  let clockPaused = false;
  let currentTime;
  try {
    for (let leadMs = 10; ; leadMs = Math.min(leadMs * 2, 50)) {
      const now = await page.evaluate(() => Date.now());
      try {
        currentTime = now + leadMs;
        clockPaused = true;
        await page.clock.pauseAt(currentTime);
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
      }
    }

    const matchers = steps.map((step) => {
      const matchRequest = step.matchRequest ?? (() => true);
      const method = step.method ?? "GET";
      return (request) => {
        const target = new URL(request.url());
        return (
          target.origin === origin &&
          target.pathname === step.pathname &&
          request.method() === method &&
          matchRequest(request)
        );
      };
    });

    let activeIndex = 0;
    const matchedRequests = new Array(steps.length).fill(null);
    const onRequest = (request) => {
      if (activeIndex < steps.length && !matchedRequests[activeIndex] && matchers[activeIndex](request)) {
        matchedRequests[activeIndex] = request;
      }
    };
    page.on("request", onRequest);

    try {
      await trigger();
      for (let i = 0; i < steps.length; i += 1) {
        activeIndex = i;
        const step = steps[i];
        const maxBudgetMs = step.expectedMs + Math.min(1_000, step.expectedMs);
        const tickMs = Math.min(250, Math.max(50, Math.floor(step.expectedMs / 2)));
        await page.evaluate(
          () => new Promise((resolve) => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve)))
        );
        const deadlineTime = currentTime + maxBudgetMs;
        while (!matchedRequests[i] && currentTime < deadlineTime) {
          const advance = Math.min(tickMs, deadlineTime - currentTime);
          await page.clock.fastForward(advance);
          currentTime += advance;
          await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
          if (matchedRequests[i]) break;
        }
        if (!matchedRequests[i]) {
          const fallback = page.waitForRequest(matchers[i], { timeout: 150 });
          void fallback.catch(() => undefined);
          matchedRequests[i] = await fallback.catch(() => null);
        }
        assert.ok(matchedRequests[i], `Expected ${step.label} to start within ${maxBudgetMs}ms of fake time`);
        // Advance activeIndex before awaiting the response so the next step's listener is active immediately.
        activeIndex = i + 1;
        const response = await matchedRequests[i].response();
        assert.ok(response, `Expected response for ${step.label}`);
        await response.finished();
      }
    } finally {
      page.off("request", onRequest);
    }

    await page.clock.resume();
    clockPaused = false;
  } finally {
    if (clockPaused) await page.clock.resume().catch(() => undefined);
  }
}

async function withPersonPage({ people, getJobs, getSaved, onEstimate, onStart }, fn) {
  const context = await sharedBrowser.newContext({ viewport: { width: 1440, height: 900 } });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    page = await context.newPage();
    page.setDefaultTimeout(15_000);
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
    await page.route(/\/v1\/jobs\/(?!events$)[^/?]+$/, (route) => {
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
    result = await fn(page, sharedUrl);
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
      throw new globalThis.AggregateError(
        [primaryError, ...teardownErrors],
        "Person one-click page failed during teardown"
      );
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Person one-click page teardown failed");
  }
  return result;
}

describe("person-one-click-calc", { concurrency: 2 }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const previewPromise = startPreview(previewScope);
      const browserPromise = launchBrowser(browserScope);
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1
          ? errors[0]
          : new globalThis.AggregateError(errors, "Person one-click suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    // Close browser before stopping preview so in-flight contexts settle cleanly.
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Person one-click suite teardown failed");
  });

  test(
    "#2687: one-click Coverage, Lineage (Y-DNA/mtDNA), and Admixture launch inline from Person page and refresh on completion",
    { timeout: 60_000 },
    async () => {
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

      await withPersonPage(
        {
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
                  op === "qc/coverage" ? { stage: "coverage", fraction: 0.42, fraction_scope: "job" } : undefined,
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.clock.install();
          const personUrl = `${url}/next/people/${slugFor(personId)}`;
          await page.goto(personUrl, { waitUntil: "domcontentloaded" });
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
          const covStart = started.find((entry) => entry.op === "qc/coverage");
          assert.ok(covStart, "Expected qc/coverage POST");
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

          await waitForPostResponse(page, url, "/v1/ops/lineage/y", () => findY.click());
          await waitForPostResponse(page, url, "/v1/ops/lineage/mt", () => findMt.click());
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

          await waitForPostResponse(page, url, "/v1/ops/ancestry/admixture", () => estimateBtn.click());
          assert.equal(new URL(page.url()).pathname, initialPath);
          assert.equal(await estimateBtn.isDisabled(), true);
          const mixStart = started.find((entry) => entry.op === "ancestry/admixture");
          assert.ok(mixStart, "Expected ancestry/admixture POST");
          assert.deepEqual(mixStart.body, { input: cramPath, download: false, network: "off" });
          assert.deepEqual(mixStart.origin, { surface: "person", people: ["Gordon Sample"] });
          await ancestryRegion.locator(`a[href="${jobPath(mixStart.id)}"]`).waitFor();

          // Verify fluid progress bar widths stretch cleanly to their parent containers without overflow.
          const progressWidths = await page.evaluate(() => {
            const covStatus = document.querySelector("#person-coverage .calc-status");
            const covBar = covStatus?.querySelector("progress");
            const compactStatus = document.querySelector(".calc-status.compact");
            const compactBar = compactStatus?.querySelector("progress");
            if (!covStatus || !covBar || !compactStatus || !compactBar) return null;
            const covStatusRect = covStatus.getBoundingClientRect();
            const covBarRect = covBar.getBoundingClientRect();
            const compactStatusRect = compactStatus.getBoundingClientRect();
            const compactBarRect = compactBar.getBoundingClientRect();
            return {
              covStatusWidth: covStatusRect.width,
              covBarWidth: covBarRect.width,
              compactStatusWidth: compactStatusRect.width,
              compactBarWidth: compactBarRect.width,
            };
          });
          assert.ok(progressWidths, "Expected both full-width and compact calc-status progress bars");
          assert.ok(
            progressWidths.covBarWidth > 300,
            `Expected full-width card progress bar (${progressWidths.covBarWidth}px) to expand past static 220px cap`
          );
          assert.ok(
            Math.abs(progressWidths.covStatusWidth - progressWidths.covBarWidth) <= 2,
            `Expected coverage progress bar (${progressWidths.covBarWidth}px) to match parent container (${progressWidths.covStatusWidth}px)`
          );
          assert.ok(
            Math.abs(progressWidths.compactStatusWidth - progressWidths.compactBarWidth) <= 2,
            `Expected compact progress bar (${progressWidths.compactBarWidth}px) to match parent container (${progressWidths.compactStatusWidth}px)`
          );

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
              summary: {
                id: mixStart.id,
                op: "ancestry/admixture",
                status: "succeeded",
                finished: "2026-12-13T10:01:02Z",
              },
              result: { metrics: { ancestry_k7_european: 0.78, ancestry_k7_middle_eastern: 0.22 } },
            },
          ];
          jobs = jobs.map((job) => ({ ...job, status: "succeeded", finished: "2026-12-13T10:01:05Z" }));

          // Trigger window focus and advance the focus debounce (100ms) + saved-results debounce (250ms).
          await awaitClockedSequence(
            page,
            url,
            () => page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus"))),
            [
              { pathname: "/api/next/jobs", expectedMs: 100, label: "focus jobs refresh" },
              {
                pathname: "/v1/jobs",
                matchRequest: (request) => new URL(request.url()).searchParams.get("source") === cramPath,
                expectedMs: 250,
                label: "saved results refresh",
              },
            ]
          );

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
    }
  );

  test(
    "#2687: missing ancestry reference data shows inline error with Reference data and Options… links, and female sample omits Find Y-DNA",
    { timeout: 45_000 },
    async () => {
      const startedOps = [];
      await withPersonPage(
        {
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
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(femaleId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Grace Sample" }).waitFor();

          const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
          await ancestryRegion.getByRole("button", { name: "Find mtDNA", exact: true }).waitFor();
          assert.equal(await ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).count(), 0);
          assert.equal(await ancestryRegion.getByRole("link", { name: "Use mtDNA instead" }).count(), 0);

          // Female Lineage card emphasizes Maternal line FIRST and quiets Paternal line with Details disclosure.
          const lineHeadings = await ancestryRegion
            .locator("dl.sheet.lineage dt strong")
            .evaluateAll((nodes) => nodes.map((node) => node.textContent?.trim()));
          assert.deepEqual(lineHeadings, ["Maternal line", "Paternal line"]);
          const paternalRow = ancestryRegion.locator("dl.sheet.lineage > div").nth(1);
          await paternalRow
            .getByText("Not applicable for female samples — Y-DNA requires a Y chromosome.", { exact: true })
            .waitFor();
          const paternalDetails = paternalRow.locator("details.summary-details");
          assert.equal(await paternalDetails.getByText(/Y-DNA haplogroups need a Y chromosome/).isVisible(), false);
          await paternalDetails.locator("summary").click();
          await paternalDetails.getByText(/Y-DNA haplogroups need a Y chromosome/).waitFor();

          // Female PersonTasks keeps primary list actionable ("Make microarray files" + "Find mtDNA haplogroup")
          // and tucks "Y-DNA unavailable" under collapsed "More tasks".
          const tasksAside = page.locator("aside.person-section");
          const primaryOptions = tasksAside.locator("> .person-options");
          await primaryOptions.getByRole("link", { name: "Make microarray files", exact: true }).waitFor();
          await primaryOptions.getByRole("link", { name: "Find mtDNA haplogroup", exact: true }).waitFor();
          assert.equal(await primaryOptions.getByText("Y-DNA unavailable").count(), 0);
          const moreTasks = tasksAside.locator("details.person-more-tasks");
          assert.equal(await moreTasks.getByText("Y-DNA unavailable", { exact: true }).isVisible(), false);
          await moreTasks.locator("summary").click();
          await moreTasks.getByText("Y-DNA unavailable", { exact: true }).waitFor();
          await moreTasks
            .getByText("Not applicable for female samples — Y-DNA requires a Y chromosome; use mtDNA instead", {
              exact: true,
            })
            .waitFor();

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
    }
  );
});
