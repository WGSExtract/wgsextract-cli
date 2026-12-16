import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const toniId = "e".repeat(32);
const zip23Id = "1".repeat(64);
const zipMhId = "2".repeat(64);
const derivedRawId = "3".repeat(64);
const makingRawId = "4".repeat(64);
const onlineRawId = "5".repeat(64);
const unassignedRawId = "6".repeat(64);
const zip23Path = "/fixture/toni/23andme_v5.zip";
const zipMhPath = "/fixture/toni/myheritage_v2.zip";
const derivedRawPath = "/fixture/toni/WGSEv6/toni_derived_v3.txt";
const makingRawPath = "/fixture/toni/making_chip.txt";
const onlineRawPath = "/fixture/toni/cloud_chip.txt";
const unassignedRawPath = "/fixture/unassigned/unassigned_kit.zip";

function myHeritageChipResult() {
  return {
    metrics: {
      probes: 700000,
      nocalls: 7000,
      build: "hg19",
      inferred_sex: "Female",
      revision: "myheritage_v2",
    },
    details: {
      vendor_version: "MyHeritage v2",
      totals: { num_probes: 700000, nocalls: 7000 },
    },
    outputs: [{ path: "/fixture/toni/WGSEv6/myheritage_v2_raw_info.html", role: "raw_info_html" }],
  };
}

async function refreshCompletedChipJob(page, url, sourcePath) {
  await awaitClockedSequence(
    page,
    url,
    () => page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus"))),
    [
      { pathname: "/api/next/jobs", expectedMs: 100, label: "focus jobs refresh" },
      {
        pathname: "/v1/jobs",
        matchRequest: (request) => new URL(request.url()).searchParams.get("source") === sourcePath,
        expectedMs: 250,
        label: "saved results refresh",
      },
    ]
  );
}

async function visibleProgressCount(page) {
  return page.evaluate(
    () =>
      [...document.querySelectorAll("progress")].filter((el) => {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && globalThis.getComputedStyle(el).visibility !== "hidden";
      }).length
  );
}

async function visiblePercentCount(page, label) {
  return page.evaluate((needle) => {
    const text = document.body.innerText ?? "";
    let count = 0;
    let index = 0;
    while ((index = text.indexOf(needle, index)) !== -1) {
      count += 1;
      index += needle.length;
    }
    return count;
  }, label);
}

let sharedUrl;
let sharedBrowser;

function jobPath(id) {
  return `/next/jobs/${id.slice(0, 8)}`;
}

function decodeOrigin(header) {
  assert.ok(header, "Expected X-WGSE-Origin header");
  return JSON.parse(decodeURIComponent(header));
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

async function withPersonPage(
  { people, unassigned = () => [], getJobs, getSaved, onEstimate, onStart, remote = false },
  fn
) {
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
      globalThis.__GFC_API_TOKEN__ = "test-person-microarray";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote,
          network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    await page.route(remote ? "**/api/next/library" : "**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "v1", people: people(), unassigned: unassigned(), unlisted: [] } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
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
        "Person microarray stats page failed during teardown"
      );
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Person microarray stats teardown failed");
  }
  return result;
}

describe("person-microarray-stats", { concurrency: 2 }, () => {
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
          : new globalThis.AggregateError(errors, "Person microarray stats suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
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
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "Person microarray stats teardown failed");
  });

  test(
    "#2731: microarray-only person sees sidebar links and opens File Detail page for one-click Microarray stats and inline summary",
    { timeout: 60_000 },
    async () => {
      let jobs = [];
      let saved = [];
      const started = [];

      const people = () => [
        {
          id: toniId,
          name: "Toni Li",
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              location: zip23Path,
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
            },
            {
              id: zipMhId,
              name: "myheritage_v2.zip",
              location: zipMhPath,
              kind: "RAW",
              size_bytes: 8_200_000,
              status: "ready",
              build: "GRCh37",
            },
            {
              id: derivedRawId,
              name: "toni_derived_v3.txt",
              location: derivedRawPath,
              kind: "RAW",
              size_bytes: 6_100_000,
              status: "ready",
              build: "GRCh37",
              origin: "generated",
              folder: "WGSEv6",
              source_ids: [zip23Id],
              person_sources_complete: true,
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
            const id = request.headers()["x-wgse-job-id"] || `chip-job-${started.length + 1}`;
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
                progress: { stage: "raw_info", fraction: 0.55, fraction_scope: "job" },
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.clock.install();
          await page.goto(`${url}/next/people/${slugFor(toniId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name
          const initialPath = new URL(page.url()).pathname;

          // Sidebar gives microarray-only people a clear heading and microarray quick links.
          await page.getByRole("heading", { level: 2, name: "Do with these microarray files", exact: true }).waitFor();
          await page.getByRole("link", { name: "Inspect microarray file", exact: true }).waitFor();
          await page.getByRole("link", { name: "Compare microarray files", exact: true }).waitFor();
          await page.getByRole("link", { name: "Liftover microarray file", exact: true }).waitFor();
          await page.getByRole("link", { name: "Merge microarray files", exact: true }).waitFor();

          // Person page no longer renders standalone Microarray stats card.
          assert.equal(await page.locator("#person-microarray-stats").count(), 0);

          // Click myheritage_v2.zip title to open its dedicated File Detail page.
          await page.getByRole("link", { name: "myheritage_v2.zip", exact: true }).click(); // locator-guard: dynamic — fixture filename
          await page.getByRole("heading", { level: 1, name: "myheritage_v2.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          const detailPath = new URL(page.url()).pathname;
          assert.notEqual(detailPath, initialPath);

          // Microarray stats card on File Detail page shows primary one-click button and Options… link.
          const stats = page.getByRole("region", { name: "Microarray stats", exact: true });
          const calcBtn = stats.getByRole("button", { name: "Calculate microarray stats", exact: true });
          const optionsLink = stats.getByRole("link", { name: "Options…", exact: true });
          await calcBtn.waitFor();
          assert.match(await optionsLink.getAttribute("href"), /\/next\/task\/raw-data\/.+\?tool=chip-info$/);

          // Launch one-click info/chip with detailed: true.
          await calcBtn.click();
          assert.equal(new URL(page.url()).pathname, detailPath);
          await stats.getByText("Calculating… 55%", { exact: true }).waitFor();
          assert.equal(await calcBtn.isDisabled(), true);

          const chipStart = started.find((entry) => entry.op === "info/chip");
          assert.ok(chipStart, "Expected info/chip POST");
          assert.deepEqual(chipStart.body, { input: zipMhPath, detailed: true });
          assert.deepEqual(chipStart.origin, { surface: "person", people: ["Toni Li"] });
          assert.equal(
            await stats.getByRole("link", { name: "View job", exact: true }).getAttribute("href"),
            jobPath(chipStart.id)
          );

          await assertMainFits(page);
          await page.setViewportSize({ width: 390, height: 844 });
          await assertMainFits(page);
          await page.setViewportSize({ width: 1440, height: 900 });

          // Complete job and verify inline summary + View report link appear automatically.
          const chipResult = myHeritageChipResult();
          saved = [
            {
              source: zipMhPath,
              summary: {
                id: chipStart.id,
                op: "info/chip",
                status: "succeeded",
                finished: "2026-12-13T10:00:10Z",
              },
              result: chipResult,
            },
          ];
          jobs = jobs.map((job) => ({
            ...job,
            status: "succeeded",
            finished: "2026-12-13T10:00:10Z",
            result: chipResult,
          }));
          await refreshCompletedChipJob(page, url, zipMhPath);

          await stats.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
          assert.equal(
            await stats.getByRole("link", { name: "View report", exact: true }).getAttribute("href"),
            jobPath(chipStart.id)
          );
          await stats.getByText("MyHeritage v2", { exact: true }).waitFor(); // locator-guard: dynamic — fixture chip label
          await stats.getByText("700,000", { exact: true }).waitFor(); // locator-guard: dynamic — fixture marker count
          await stats.getByText("99%", { exact: true }).waitFor(); // locator-guard: dynamic — fixture call rate
          await stats.getByText("28.4% het", { exact: true }).waitFor(); // locator-guard: dynamic — fixture zygosity
          await stats.getByText("Female", { exact: true }).waitFor(); // locator-guard: dynamic — fixture inferred sex

          // Navigating back to the person page and opening the other file shows its independent Calculate button.
          await page.getByRole("link", { name: "Toni Li", exact: true }).first().click(); // locator-guard: dynamic — fixture person name
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.getByRole("link", { name: "23andme_v5.zip", exact: true }).click(); // locator-guard: dynamic — fixture filename
          await page.getByRole("heading", { level: 1, name: "23andme_v5.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          await stats.getByRole("button", { name: "Calculate microarray stats", exact: true }).waitFor();
          await assertMainFits(page);
        }
      );
    }
  );

  test(
    "#2731: cloud-evicted microarray file prompts OnlineOnlyDialog and retries with approval digest; remote mode stays read-only",
    { timeout: 45_000 },
    async () => {
      const approvalDigest = "sha256:microarray-online-only-1";
      let startApprovals = [];
      let jobs = [];

      const singlePerson = () => [
        {
          id: toniId,
          name: "Toni Li",
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              location: zip23Path,
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
            },
          ],
        },
      ];

      await withPersonPage(
        {
          people: singlePerson,
          getJobs: () => jobs,
          getSaved: () => [],
          onEstimate: () => ({
            ready: true,
            diagnostics: [
              {
                code: "input_online_only",
                severity: "warning",
                path: zip23Path,
                message: "23andme_v5.zip is stored online only.",
              },
            ],
            online_only_digest: approvalDigest,
            online_only_references: [],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          }),
          onStart: (op, body, request) => {
            if (op !== "info/chip") {
              return {
                status: 409,
                json: { code: "file_online_only", error: "23andme_v5.zip is stored online only." },
              };
            }
            const id = request.headers()["x-wgse-job-id"] || "chip-online-job";
            const params = new URL(request.url()).searchParams;
            startApprovals.push({
              op,
              body,
              allowOnlineOnly: params.get("allow_online_only"),
              digest: params.get("online_only_digest"),
            });
            jobs = [
              {
                id,
                op,
                status: "running",
                created: "2026-12-13T10:00:00Z",
                started: "2026-12-13T10:00:01Z",
                inputs: { paths: [body.input] },
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(toniId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.getByRole("link", { name: "23andme_v5.zip", exact: true }).click(); // locator-guard: dynamic — fixture filename
          await page.getByRole("heading", { level: 1, name: "23andme_v5.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

          const stats = page.getByRole("region", { name: "Microarray stats", exact: true });
          await stats.getByRole("button", { name: "Calculate microarray stats", exact: true }).click();
          const downloadBtn = stats.getByRole("button", { name: "Download and continue", exact: true });
          await downloadBtn.waitFor();
          assert.equal(startApprovals.length, 0, "Must not start before online-only confirmation");

          await downloadBtn.click();
          const dialog = page.getByRole("dialog");
          await dialog.waitFor();
          await dialog.getByRole("button", { name: "Download and continue", exact: true }).click();
          await stats.getByRole("link", { name: "View job", exact: true }).waitFor();
          assert.equal(startApprovals.length, 1);
          assert.equal(startApprovals[0].op, "info/chip");
          assert.deepEqual(startApprovals[0].body, { input: zip23Path, detailed: true });
          assert.equal(startApprovals[0].allowOnlineOnly, "1");
          assert.equal(startApprovals[0].digest, approvalDigest);
        }
      );

      // Remote read-only session uses real redacted shapes: library files omit location/path
      // and remote job rows omit input paths. Controls stay hidden cleanly without faking paths.
      let remoteSourceLookups = 0;
      const redactedRemotePeople = () => [
        {
          id: toniId,
          name: "Toni Li",
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
              kit: "23andMe v5",
            },
          ],
        },
      ];
      const redactedRemoteJob = {
        id: "remotechip01",
        op: "info/chip",
        status: "succeeded",
        created: "2026-12-13T09:00:00Z",
        finished: "2026-12-13T09:00:05Z",
      };
      await withPersonPage(
        {
          remote: true,
          people: redactedRemotePeople,
          getJobs: () => [redactedRemoteJob],
          getSaved: () => {
            remoteSourceLookups += 1;
            return [];
          },
          onStart: () => {
            throw new Error("Remote mode must not start jobs");
          },
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(toniId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.getByRole("link", { name: "23andme_v5.zip", exact: true }).click(); // locator-guard: dynamic — fixture filename
          await page.getByRole("heading", { level: 1, name: "23andme_v5.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

          const stats = page.getByRole("region", { name: "Microarray stats", exact: true });
          await stats.getByText("23andMe v5", { exact: true }).waitFor(); // locator-guard: dynamic — fixture chip label
          await stats.getByText("GRCh37", { exact: true }).waitFor(); // locator-guard: dynamic — fixture build
          assert.equal(await stats.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(), 0);
          assert.equal(await stats.getByRole("button", { name: "Recalculate", exact: true }).count(), 0);
          assert.equal(await stats.getByRole("link", { name: "Options…", exact: true }).count(), 0);
          assert.equal(await stats.getByRole("link", { name: "Microarray options", exact: true }).count(), 0);
          assert.equal(
            await page
              .locator(".source-files")
              .getByRole("button", { name: "Calculate microarray stats", exact: true })
              .count(),
            0
          );
          assert.equal(
            await stats
              .getByText(
                "Calculate microarray stats to see chip revision, call rate, zygosity, and inferred sex for this file.",
                { exact: true }
              )
              .count(),
            0
          );
          assert.equal(remoteSourceLookups, 0);

          // Library All files view also stays strictly read-only in remote sessions.
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
          await page.getByText("All files", { exact: true }).click();
          await page.locator(".file-row", { hasText: "23andme_v5.zip" }).waitFor();
          assert.equal(await page.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(), 0);
          assert.equal(remoteSourceLookups, 0);
        }
      );
    }
  );

  test(
    "ann-a9b90d70: Person page file list exposes Calculate microarray stats quick action, syncs section, keeps single progress bar, and updates row on completion",
    { timeout: 60_000 },
    async () => {
      let jobs = [];
      let saved = [];
      const started = [];

      const people = () => [
        {
          id: toniId,
          name: "Toni Li",
          sex_evidence: { value: "Female", source: "declared", declared: true, confidence: "high" },
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              location: zip23Path,
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
            },
            {
              id: zipMhId,
              name: "myheritage_v2.zip",
              location: zipMhPath,
              kind: "RAW",
              size_bytes: 8_200_000,
              status: "ready",
              build: "GRCh37",
            },
            {
              id: makingRawId,
              name: "making_chip.txt",
              location: makingRawPath,
              kind: "RAW",
              size_bytes: 4_000_000,
              status: "being_made",
            },
            {
              id: onlineRawId,
              name: "cloud_chip.txt",
              location: onlineRawPath,
              kind: "RAW",
              size_bytes: 5_000_000,
              status: "online_only",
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
            const id = request.headers()["x-wgse-job-id"] || `chip-row-job-${started.length + 1}`;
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
                progress: { stage: "raw_info", fraction: 0.55, fraction_scope: "job" },
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.clock.install();
          await page.goto(`${url}/next/people/${slugFor(toniId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name

          const sourceList = page.locator(".source-files");
          const row23 = sourceList.locator(".file-row", { hasText: "23andme_v5.zip" });
          const rowMh = sourceList.locator(".file-row", { hasText: "myheritage_v2.zip" });
          const rowMaking = sourceList.locator(".file-row", { hasText: "making_chip.txt" });
          const rowOnline = sourceList.locator(".file-row", { hasText: "cloud_chip.txt" });

          await row23.getByRole("button", { name: "Calculate microarray stats", exact: true }).waitFor();
          const rowMhBtn = rowMh.getByRole("button", { name: "Calculate microarray stats", exact: true });
          await rowMhBtn.waitFor();
          assert.equal(await sourceList.locator("[data-kind='primary']").count(), 0);
          assert.equal(
            await rowMaking.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(),
            0
          );
          assert.equal(
            await rowOnline.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(),
            0
          );

          // Launch from the second file row: selects it in PersonMicroarrayStats and runs info/chip inline.
          await rowMhBtn.click();
          const stats = page.getByRole("region", { name: "Microarray stats", exact: true });
          const select = stats.getByLabel("Microarray file", { exact: true });
          await stats.getByText("Calculating… 55%", { exact: true }).waitFor();
          assert.equal(await select.inputValue(), zipMhId);
          assert.equal(await rowMhBtn.isDisabled(), true);

          const chipStart = started.find((entry) => entry.op === "info/chip");
          assert.ok(chipStart, "Expected info/chip POST from file row");
          assert.deepEqual(chipStart.body, { input: zipMhPath, detailed: true });
          assert.deepEqual(chipStart.origin, { surface: "person", people: ["Toni Li"] });
          assert.equal(
            await rowMh.getByRole("link", { name: "View job", exact: true }).getAttribute("href"),
            jobPath(chipStart.id)
          );
          assert.equal(await rowMh.getByRole("status").count(), 0, "Non-owner row omits duplicate live status region");
          assert.equal(await rowMh.getByText("55%").count(), 0, "Non-owner row omits duplicate percentage"); // locator-guard: dynamic — fixture progress percentage
          assert.equal(await visiblePercentCount(page, "55%"), 1, "Only the progress owner announces live percentage");
          assert.equal(await visibleProgressCount(page), 1, "Single progress bar while both section and row track job");

          // Selecting the other file in PersonMicroarrayStats transfers ownership (progress bar + percentage) to the running row.
          await select.selectOption(zip23Id);
          await rowMh.getByText("Calculating… 55%", { exact: true }).waitFor();
          await rowMh.locator("progress").waitFor();
          assert.equal(
            await visiblePercentCount(page, "55%"),
            1,
            "Still one live percentage after switching section file"
          );
          assert.equal(await visibleProgressCount(page), 1, "Still one progress bar after switching section file");

          await assertMainFits(page);
          await page.setViewportSize({ width: 390, height: 844 });
          await assertMainFits(page);
          await page.setViewportSize({ width: 1440, height: 900 });

          // Complete job and verify both the file row and PersonMicroarrayStats update.
          const chipResult = myHeritageChipResult();
          saved = [
            {
              source: zipMhPath,
              summary: {
                id: chipStart.id,
                op: "info/chip",
                status: "succeeded",
                finished: "2026-12-13T10:00:10Z",
              },
              result: chipResult,
            },
          ];
          jobs = jobs.map((job) => ({
            ...job,
            status: "succeeded",
            finished: "2026-12-13T10:00:10Z",
            result: chipResult,
          }));
          await refreshCompletedChipJob(page, url, zipMhPath);

          assert.equal(
            await rowMh.getByRole("link", { name: "View report", exact: true }).getAttribute("href"),
            jobPath(chipStart.id)
          );
          await rowMh.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
          assert.equal(await sourceList.locator("[data-kind='primary']").count(), 0);
        }
      );
    }
  );

  test(
    "ann-a9b90d70: Library All files and unassigned RAW rows launch Calculate microarray stats inline and handle OnlineOnlyDialog",
    { timeout: 60_000 },
    async () => {
      const approvalDigest = "sha256:library-raw-online-only-1";
      let jobs = [];
      let saved = [];
      const started = [];

      const people = () => [
        {
          id: toniId,
          name: "Toni Li",
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              location: zip23Path,
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
            },
            {
              id: makingRawId,
              name: "making_chip.txt",
              location: makingRawPath,
              kind: "RAW",
              size_bytes: 4_000_000,
              status: "being_made",
            },
            {
              id: onlineRawId,
              name: "cloud_chip.txt",
              location: onlineRawPath,
              kind: "RAW",
              size_bytes: 5_000_000,
              status: "online_only",
            },
          ],
        },
      ];
      const unassigned = () => [
        {
          id: unassignedRawId,
          name: "unassigned_kit.zip",
          location: unassignedRawPath,
          kind: "RAW",
          size_bytes: 6_500_000,
          status: "ready",
          build: "GRCh37",
        },
      ];

      await withPersonPage(
        {
          people,
          unassigned,
          getJobs: () => jobs,
          getSaved: () => saved,
          onEstimate: (body) => {
            if (body?.params?.input === unassignedRawPath) {
              return {
                ready: true,
                diagnostics: [
                  {
                    code: "input_online_only",
                    severity: "warning",
                    path: unassignedRawPath,
                    message: "unassigned_kit.zip is stored online only.",
                  },
                ],
                online_only_digest: approvalDigest,
                online_only_references: [],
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
          onStart: (op, body, request) => {
            const id = request.headers()["x-wgse-job-id"] || `lib-chip-job-${started.length + 1}`;
            const params = new URL(request.url()).searchParams;
            started.push({
              op,
              body,
              id,
              origin: decodeOrigin(request.headers()["x-wgse-origin"]),
              allowOnlineOnly: params.get("allow_online_only"),
              digest: params.get("online_only_digest"),
            });
            jobs = [
              ...jobs,
              {
                id,
                op,
                status: "running",
                created: "2026-12-13T10:00:00Z",
                started: "2026-12-13T10:00:01Z",
                inputs: { paths: [body.input] },
                progress: { stage: "raw_info", fraction: 0.55, fraction_scope: "job" },
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.clock.install();
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
          await page.getByText("All files", { exact: true }).click();

          const row23 = page.locator(".file-row", { hasText: "23andme_v5.zip" });
          const rowMaking = page.locator(".file-row", { hasText: "making_chip.txt" });
          const rowOnline = page.locator(".file-row", { hasText: "cloud_chip.txt" });
          const rowUnassigned = page.locator(".file-row", { hasText: "unassigned_kit.zip" });

          const btn23 = row23.getByRole("button", { name: "Calculate microarray stats", exact: true });
          const btnUnassigned = rowUnassigned.getByRole("button", { name: "Calculate microarray stats", exact: true });
          await btn23.waitFor();
          await btnUnassigned.waitFor();
          assert.equal(
            await rowMaking.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(),
            0
          );
          assert.equal(
            await rowOnline.getByRole("button", { name: "Calculate microarray stats", exact: true }).count(),
            0
          );

          // Launch from Library All files row for Toni Li.
          await btn23.click();
          await row23.getByRole("link", { name: "View job", exact: true }).waitFor();
          const toniStart = started.find((entry) => entry.body.input === zip23Path);
          assert.ok(toniStart, "Expected info/chip POST for Library All files row");
          assert.deepEqual(toniStart.body, { input: zip23Path, detailed: true });
          assert.deepEqual(toniStart.origin, { surface: "library", people: ["Toni Li"] });
          assert.equal(
            await row23.getByRole("link", { name: "View job", exact: true }).getAttribute("href"),
            jobPath(toniStart.id)
          );
          assert.equal(await row23.getByRole("status").count(), 0, "Non-owner Library row omits duplicate live status");
          assert.equal(await row23.getByText("55%").count(), 0, "Non-owner Library row omits duplicate percentage"); // locator-guard: dynamic — fixture progress percentage
          assert.equal(await visiblePercentCount(page, "55%"), 1, "Person header alone announces 55%");
          assert.equal(await visibleProgressCount(page), 1, "Person header and file row do not duplicate progress bar");

          // Cloud-evicted unassigned RAW file prompts OnlineOnlyDialog right in its file row.
          await btnUnassigned.click();
          const downloadBtn = rowUnassigned.getByRole("button", { name: "Download and continue", exact: true });
          await downloadBtn.waitFor();
          assert.equal(
            started.filter((entry) => entry.body.input === unassignedRawPath).length,
            0,
            "Must not start unassigned online-only file before confirmation"
          );

          await downloadBtn.click();
          const dialog = page.getByRole("dialog");
          await dialog.waitFor();
          await dialog.getByRole("button", { name: "Download and continue", exact: true }).click();
          await rowUnassigned.getByText("Calculating… 55%", { exact: true }).waitFor();
          await rowUnassigned.getByRole("link", { name: "View job", exact: true }).waitFor();
          const unassignedStart = started.find((entry) => entry.body.input === unassignedRawPath);
          assert.ok(unassignedStart, "Expected info/chip POST for unassigned row after online-only approval");
          assert.deepEqual(unassignedStart.body, { input: unassignedRawPath, detailed: true });
          assert.deepEqual(unassignedStart.origin, { surface: "library", people: [] });
          assert.equal(unassignedStart.allowOnlineOnly, "1");
          assert.equal(unassignedStart.digest, approvalDigest);
          assert.equal(await visibleProgressCount(page), 2, "Two distinct running jobs show two progress bars total");

          // Complete Toni's job and verify Library All files row updates to View report + Recalculate.
          const chipResult = {
            metrics: { probes: 638463, nocalls: 6400, build: "hg19", inferred_sex: "Female", revision: "23andme_v5" },
            details: { vendor_version: "23andMe v5", totals: { num_probes: 638463, nocalls: 6400 } },
            outputs: [{ path: "/fixture/toni/WGSEv6/23andme_v5_raw_info.html", role: "raw_info_html" }],
          };
          saved = [
            {
              source: zip23Path,
              summary: {
                id: toniStart.id,
                op: "info/chip",
                status: "succeeded",
                finished: "2026-12-13T10:00:10Z",
              },
              result: chipResult,
            },
          ];
          jobs = jobs.map((job) =>
            job.id === toniStart.id
              ? { ...job, status: "succeeded", finished: "2026-12-13T10:00:10Z", result: chipResult }
              : job
          );
          await refreshCompletedChipJob(page, url, zip23Path);

          assert.equal(
            await row23.getByRole("link", { name: "View report", exact: true }).getAttribute("href"),
            jobPath(toniStart.id)
          );
          await row23.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
          await assertMainFits(page);
        }
      );
    }
  );

  test(
    "ann-a9b90d70: pending info/chip estimate from Library All files stays busy across navigation to Person page and submits once",
    { timeout: 60_000 },
    async () => {
      let jobs = [];
      let saved = [];
      const started = [];
      let releaseEstimate;
      let estimateCount = 0;
      const estimateEntered = new Promise((resolve) => {
        releaseEstimate = { notifyEntered: resolve };
      });
      const estimateGate = new Promise((resolve) => {
        releaseEstimate.allow = resolve;
      });

      const people = () => [
        {
          id: toniId,
          name: "Toni Li",
          sex_evidence: { value: "Female", source: "declared", declared: true, confidence: "high" },
          files: [
            {
              id: zip23Id,
              name: "23andme_v5.zip",
              location: zip23Path,
              kind: "RAW",
              size_bytes: 7_500_000,
              status: "ready",
              build: "GRCh37",
            },
          ],
        },
      ];

      await withPersonPage(
        {
          people,
          getJobs: () => jobs,
          getSaved: () => saved,
          onEstimate: async () => {
            estimateCount += 1;
            releaseEstimate.notifyEntered();
            await estimateGate;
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
          onStart: (op, body, request) => {
            const id = request.headers()["x-wgse-job-id"] || `cross-route-chip-${started.length + 1}`;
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
                progress: { stage: "raw_info", fraction: 0.55, fraction_scope: "job" },
              },
            ];
            return { status: 202, json: { id } };
          },
        },
        async (page, url) => {
          await page.clock.install();
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
          await page.getByText("All files", { exact: true }).click();

          const libRow = page.locator(".file-row", { hasText: "23andme_v5.zip" });
          const libBtn = libRow.getByRole("button", { name: "Calculate microarray stats", exact: true });
          await libBtn.click();
          await estimateEntered;
          assert.equal(await libRow.getByRole("button", { name: "Starting…", exact: true }).isDisabled(), true);

          // Navigate from Library -> Person page while /v1/estimate is still in flight.
          await page.locator("main").getByRole("link", { name: "Toni Li", exact: true }).click(); // locator-guard: dynamic — fixture person name
          await page.getByRole("heading", { level: 1, name: "Toni Li" }).waitFor(); // locator-guard: dynamic — fixture person name

          const stats = page.getByRole("region", { name: "Microarray stats", exact: true });
          const statsStartingBtn = stats.getByRole("button", { name: "Starting…", exact: true });
          await statsStartingBtn.waitFor();
          assert.equal(await statsStartingBtn.isDisabled(), true, "Person card stays busy during in-flight estimate");

          const personRow = page.locator(".source-files .file-row", { hasText: "23andme_v5.zip" });
          const rowStartingBtn = personRow.getByRole("button", { name: "Starting…", exact: true });
          await rowStartingBtn.waitFor();
          assert.equal(await rowStartingBtn.isDisabled(), true, "Person file row stays busy during in-flight estimate");
          assert.equal(started.length, 0, "Job has not submitted yet while estimate is held open");

          // Release /v1/estimate and verify only one info/chip submission occurs and reconciles on Person page.
          releaseEstimate.allow();
          await stats.getByText("Calculating… 55%", { exact: true }).waitFor();
          await personRow.getByRole("link", { name: "View job", exact: true }).waitFor();
          assert.equal(estimateCount, 1, "Only one /v1/estimate call occurred");
          assert.equal(
            started.filter((entry) => entry.op === "info/chip").length,
            1,
            "Only one info/chip job was submitted across route navigation"
          );
          assert.deepEqual(started[0].body, { input: zip23Path, detailed: true });
          assert.deepEqual(started[0].origin, { surface: "library", people: ["Toni Li"] });
          assert.equal(await visiblePercentCount(page, "55%"), 1);
          assert.equal(await visibleProgressCount(page), 1);

          // Complete job and verify shared entry cleans up and updates Person page cleanly.
          const chipResult = myHeritageChipResult();
          saved = [
            {
              source: zip23Path,
              summary: {
                id: started[0].id,
                op: "info/chip",
                status: "succeeded",
                finished: "2026-12-13T10:00:10Z",
              },
              result: chipResult,
            },
          ];
          jobs = jobs.map((job) => ({
            ...job,
            status: "succeeded",
            finished: "2026-12-13T10:00:10Z",
            result: chipResult,
          }));
          await refreshCompletedChipJob(page, url, zip23Path);

          await stats.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
          await personRow.getByRole("button", { name: "Recalculate", exact: true }).waitFor();
          assert.equal(
            await personRow.getByRole("link", { name: "View report", exact: true }).getAttribute("href"),
            jobPath(started[0].id)
          );
        }
      );
    }
  );
});
