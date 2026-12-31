import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { expect } from "playwright/test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { readPanel } from "../scripts/ancestry-region-colours.mjs";

const output = fileURLToPath(new URL("../../../out/w5/", import.meta.url));
const SHARED_PREVIEW_ARGS = ["--mock-speed", "3600", "--mock-guided", "--mock-tool-jobs"];

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function flushPageTasks(page) {
  await page.evaluate(
    () =>
      new Promise((resolve) => {
        const channel = new globalThis.MessageChannel();
        channel.port1.onmessage = () => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve));
        channel.port2.postMessage(null);
      })
  );
}

async function awaitRequestResponse(request, timeoutMs, label) {
  let timer;
  const responsePromise = request.response().then(async (settled) => {
    assert.ok(settled, `Expected response for ${label}`);
    await settled.finished();
    return settled;
  });
  void responsePromise.catch(() => undefined);
  try {
    return await Promise.race([
      responsePromise,
      new Promise((_, reject) => {
        timer = setTimeout(
          () => reject(new Error(`Timed out waiting ${timeoutMs}ms for response to ${label}`)),
          timeoutMs
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function awaitClockedResponse(
  page,
  {
    trigger,
    waitForReady = async () => undefined,
    matchRequest,
    expectedDelayMs,
    responseTimeoutMs = 5_000,
    label = "debounced request",
  }
) {
  const maxBudgetMs = expectedDelayMs + Math.min(1_000, expectedDelayMs);
  const tickMs = Math.min(200, Math.max(75, Math.floor(expectedDelayMs / 2)));
  let startedRequest = null;
  const onRequest = (request) => {
    if (!startedRequest && matchRequest(request)) startedRequest = request;
  };
  page.on("request", onRequest);
  let clockPaused = false;
  try {
    let startTime;
    let lastPauseError;
    let leadMs = 10;
    for (let attempt = 0; attempt < 5; attempt += 1) {
      const now = await page.evaluate(() => Date.now());
      try {
        startTime = now + leadMs;
        clockPaused = true;
        await page.clock.pauseAt(startTime);
        lastPauseError = undefined;
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
        clockPaused = false;
        lastPauseError = error;
        leadMs = Math.min(leadMs * 2, 500);
      }
    }
    if (lastPauseError) throw lastPauseError;
    await trigger();
    await waitForReady();
    await flushPageTasks(page);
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
      const fallback = page.waitForRequest(matchRequest, { timeout: 150 });
      void fallback.catch(() => undefined);
      startedRequest = await fallback.catch(() => null);
    }
    assert.ok(startedRequest, `Expected ${label} to start within ${maxBudgetMs}ms of fake time`);
    await page.clock.resume();
    clockPaused = false;
    return await awaitRequestResponse(startedRequest, responseTimeoutMs, label);
  } finally {
    if (clockPaused) await page.clock.resume().catch(() => undefined);
    page.off("request", onRequest);
  }
}

async function gotoAndLoadSavedResults(page, href, { waitUntil, ready } = {}) {
  const origin = new URL(href).origin;
  const isSavedRequest = (request) => {
    const target = new URL(request.url());
    return (
      target.origin === origin &&
      target.pathname === "/v1/jobs" &&
      target.searchParams.has("source") &&
      request.method() === "GET"
    );
  };
  const isJobsListResponse = (res) => {
    if (res.request().method() !== "GET") return false;
    const target = new URL(res.url());
    return (
      target.origin === origin &&
      (target.pathname === "/api/next/jobs" || (target.pathname === "/v1/jobs" && !target.searchParams.has("source")))
    );
  };
  const libraryResponse = page.waitForResponse(
    (res) => {
      const target = new URL(res.url());
      return target.origin === origin && target.pathname === "/v1/library" && res.request().method() === "GET";
    },
    { timeout: 10_000 }
  );
  void libraryResponse.catch(() => undefined);
  const jobsListResponse = page.waitForResponse(isJobsListResponse, { timeout: 10_000 });
  void jobsListResponse.catch(() => undefined);
  return awaitClockedResponse(page, {
    trigger: () => page.goto(href, waitUntil ? { waitUntil } : undefined),
    waitForReady: async () => {
      await (await libraryResponse).finished();
      await (await jobsListResponse).finished();
      if (ready) await ready();
    },
    matchRequest: isSavedRequest,
    expectedDelayMs: 250,
    responseTimeoutMs: 10_000,
    label: "/v1/jobs?source=*",
  });
}

async function triggerDebouncedResponse(
  page,
  trigger,
  matchRequest,
  expectedDelayMs,
  { waitForReady = async () => undefined } = {}
) {
  return awaitClockedResponse(page, {
    trigger,
    waitForReady,
    matchRequest,
    expectedDelayMs,
  });
}

async function submitAndAwaitGuidedJob(page, url, trigger, expectedIntervalMs = 2_000) {
  const origin = new URL(url).origin;
  const isTerminal = (status) => ["succeeded", "failed", "cancelled", "interrupted"].includes(status);
  const exactJobDetailPath = /^\/v1\/jobs\/(?!events(?:\?|$))[^/]+$/;
  const jobReads = new Map();
  const entryFor = (pathname) => {
    let entry = jobReads.get(pathname);
    if (!entry) {
      entry = { started: 0, terminal: false, pendingBodies: [], lastRequest: null };
      jobReads.set(pathname, entry);
    }
    return entry;
  };
  const onRequest = (request) => {
    if (request.method() !== "GET") return;
    const target = new URL(request.url());
    if (target.origin !== origin || !exactJobDetailPath.test(target.pathname)) return;
    const entry = entryFor(target.pathname);
    entry.started += 1;
    entry.lastRequest = request;
  };
  const onResponse = (res) => {
    if (res.request().method() !== "GET") return;
    const target = new URL(res.url());
    if (target.origin !== origin || !exactJobDetailPath.test(target.pathname)) return;
    const entry = entryFor(target.pathname);
    const bodyRead = res
      .json()
      .then((body) => {
        if (isTerminal(body?.status)) entry.terminal = true;
      })
      .catch(() => undefined);
    entry.pendingBodies.push(bodyRead);
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  const submittedPromise = page.waitForResponse(
    (response) => {
      const target = new URL(response.url());
      return (
        target.origin === origin &&
        target.pathname === "/v1/ops/ancestry/admixture" &&
        response.request().method() === "POST"
      );
    },
    { timeout: 10_000 }
  );
  void submittedPromise.catch(() => undefined);
  try {
    await trigger();
    const submitted = await submittedPromise;
    assert.equal(submitted.ok(), true, await submitted.text());
    const jobId = (await submitted.json()).id;
    const pathname = `/v1/jobs/${jobId}`;
    const entry = entryFor(pathname);
    const firstDeadline = Date.now() + 5_000;
    while (entry.started === 0 && Date.now() < firstDeadline) {
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
    }
    assert.ok(entry.started > 0, `Expected initial GET ${pathname}`);
    while (entry.pendingBodies.length === 0 && Date.now() < firstDeadline) {
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
    }
    await Promise.all(entry.pendingBodies.slice());
    if (entry.terminal) return submitted;

    // Wait for the fast mock server job (~1ms at --mock-speed 3600) to reach a terminal state before
    // advancing GuidedRun's 2s poll timer so a single poll observes the finished result.
    const serverDeadline = Date.now() + 5_000;
    while (Date.now() < serverDeadline) {
      const snap = await (
        await fetch(`${url}${pathname}`, {
          signal: globalThis.AbortSignal.timeout(Math.max(1, serverDeadline - Date.now())),
        })
      ).json();
      if (isTerminal(snap?.status)) break;
      await page.evaluate(() => new Promise((resolve) => globalThis.requestAnimationFrame(resolve)));
    }
    await Promise.all(entry.pendingBodies.slice());
    if (entry.terminal) return submitted;

    const beforeStarted = entry.started;
    const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
    let polledRequest = null;
    const trackPoll = (request) => {
      if (polledRequest || request.method() !== "GET") return;
      const target = new URL(request.url());
      if (target.origin === origin && target.pathname === pathname) polledRequest = request;
    };
    page.on("request", trackPoll);
    const settled = page.waitForResponse(
      (res) => {
        if (polledRequest) return res.request() === polledRequest;
        const target = new URL(res.url());
        return target.origin === origin && target.pathname === pathname && res.request().method() === "GET";
      },
      { timeout: 5_000 }
    );
    void settled.catch(() => undefined);
    try {
      let advanced = 0;
      while (entry.started === beforeStarted && advanced < maxBudgetMs) {
        await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
        if (entry.started > beforeStarted) break;
        const step = Math.min(500, maxBudgetMs - advanced);
        await page.clock.fastForward(step);
        advanced += step;
      }
      assert.ok(
        entry.started > beforeStarted,
        `Expected poll of ${pathname} to start within ${maxBudgetMs}ms of fake time`
      );
      const response = await settled;
      await response.finished();
      await Promise.all(entry.pendingBodies.slice());
    } finally {
      page.off("request", trackPoll);
    }
    return submitted;
  } finally {
    page.off("request", onRequest);
    page.off("response", onResponse);
  }
}

async function capture(page, name, directory = output) {
  for (const theme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: theme });
    await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
    await page.screenshot({ path: `${directory}/${name}-${theme}.png`, animations: "disabled" });
  }
}

test(
  "European ancestry keeps its swatch when another person's largest region differs",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const profiles = [
      { name: "Alex", k7: [0.468, 0.372, 0.135, 0.023], k12: [0.462, 0.377, 0.097, 0.04, 0.018, 0.004] },
      { name: "Riley", k7: [0.275, 0.45, 0.271, 0.002], k12: [0.271, 0.452, 0.181, 0.091, 0.002, 0.001] },
    ].map(({ name, k7, k12 }) => {
      const id = name.toLowerCase();
      const file = {
        id: "reads",
        location: `/data/${id}.cram`,
        name: `${id}.cram`,
        kind: "CRAM",
        size_bytes: 300,
        status: "ready",
      };
      const keys = [
        "ancestry_k7_european",
        "ancestry_k7_middle_eastern",
        "ancestry_k7_central_and_south_asian",
        "ancestry_k7_indigenous_american",
        "ancestry_k12_northern_european",
        "ancestry_k12_middle_eastern_and_mediterranean",
        "ancestry_k12_central_asian_and_iranian_plateau",
        "ancestry_k12_south_asian",
        "ancestry_k12_indigenous_american_north_and_central",
        "ancestry_k12_indigenous_american_amazonian",
      ];
      const metrics = Object.fromEntries(
        [...k7, ...k12].flatMap((share, index) => {
          const key = keys[index];
          return [
            [key, share],
            [`${key}_lower`, Math.max(0, share - 0.02)],
            [`${key}_upper`, share + 0.02],
          ];
        })
      );
      const summary = { id: `${id}-ancestry`, op: "ancestry/admixture", status: "succeeded" };
      return {
        person: { id, name, files: [file] },
        file,
        summary,
        result: { metrics: { ...metrics, synthetic_preview: true } },
      };
    });

    const directory = fileURLToPath(new URL("../../../out/ancestry-colours/", import.meta.url));
    await mkdir(directory, { recursive: true });
    const colourOf = (locator, pseudo = null) =>
      locator.evaluate(
        (element, pseudo) => element.ownerDocument.defaultView.getComputedStyle(element, pseudo).backgroundColor,
        pseudo
      );
    // The rendered results, not the page-wide load event, tell us when to check the colours.
    const european = await runConcurrent(
      profiles.map(async ({ person, file }) => {
        const page = await browser.newPage({ viewport: { width: 1440, height: 1160 }, colorScheme: "light" });
        try {
          page.setDefaultTimeout(10_000);
          await page.clock.install();
          await page.addInitScript(() => {
            globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
          });
          await page.route("**/v1/library?include_unlisted=1", (route) =>
            route.fulfill({ json: { people: profiles.map(({ person: item }) => item), unassigned: [] } })
          );
          await page.route("**/v1/jobs?source=*", (route) => {
            const source = new URL(route.request().url()).searchParams.get("source");
            return route.fulfill({
              json: {
                jobs: profiles.filter(({ file: item }) => item.location === source).map(({ summary }) => summary),
              },
            });
          });
          for (const { summary, result } of profiles) {
            await page.route(`**/v1/jobs/${summary.id}`, (route) => route.fulfill({ json: { ...summary, result } }));
          }

          await gotoAndLoadSavedResults(
            page,
            `${url}/next/task/haplogroups/${slugFor(person.id)}/${slugFor(file.id)}`,
            {
              waitUntil: "commit",
              ready: () => page.getByRole("heading", { name: `Ancestry and lineage for ${person.name}` }).waitFor(),
            }
          );
          await page.getByText("Continental", { exact: true }).first().click();
          const row = page
            .getByRole("row")
            .filter({ has: page.getByRole("rowheader", { name: "European", exact: true }) }); // locator-guard: dynamic — fixture result value
          const first = page.getByRole("rowheader").first();
          const dominant = person.id === "alex" ? "European" : "Middle Eastern";
          assert.equal((await first.innerText()).trim(), dominant);
          const centralAndSouthAsian = page.getByRole("rowheader", { name: "Central and South Asian", exact: true }); // locator-guard: dynamic — fixture result value
          assert.equal((await centralAndSouthAsian.innerText()).trim(), "Central and South Asian");
          const swatch = await colourOf(row.locator(".ancestry-swatch"));
          assert.equal(await colourOf(row.locator(".interval-share")), swatch);
          const segments = page.locator(".ancestry-chart > span");
          assert.equal(await colourOf(segments.nth(person.id === "alex" ? 0 : 1)), swatch);
          await capture(page, `${person.id}-k7`, directory);
          await page.emulateMedia({ colorScheme: "light" });
          await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
          await page.getByText("Sub-continental", { exact: true }).first().click();
          const northernEuropean = page.getByRole("rowheader", { name: "Northern European", exact: true }); // locator-guard: dynamic — fixture result value
          assert.equal(await colourOf(northernEuropean.locator(".ancestry-swatch")), swatch);
          await capture(page, `${person.id}-k12`, directory);
          await page.emulateMedia({ colorScheme: "light" });
          await page.waitForFunction(() => document.documentElement.dataset.theme === "light");

          await gotoAndLoadSavedResults(page, `${url}/next/people/${slugFor(person.id)}`, { waitUntil: "commit" });
          const summary = page.getByRole("region", { name: "Ancestry and lineage results" });
          const legend = summary.getByRole("list", { name: "Largest reported components" });
          const librarySegments = summary.locator(".ancestry-chart > span");
          const leadingRegions = person.id === "alex" ? ["European", "Middle Eastern"] : ["Middle Eastern", "European"];
          for (const [index, region] of leadingRegions.entries()) {
            const entry = legend.getByRole("listitem").filter({ hasText: new RegExp(`^${region}\\b`) });
            const legendColour = await colourOf(entry, "::before");
            assert.equal(await colourOf(librarySegments.nth(index)), legendColour, `${person.name}: ${region}`);
            if (region === "European") assert.equal(legendColour, swatch);
          }
          await capture(page, `${person.id}-library`, directory);
          await page.emulateMedia({ colorScheme: "light" });
          return swatch;
        } finally {
          await page.close();
        }
      })
    );
    assert.equal(european[0], european[1]);
  }
);

test(
  "guided ancestry estimates a kit and offers haplogroups with microarray warning",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await page.clock.install();
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, values: { output_directory: "/results" } } })
    );
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });

    const origin = new URL(url).origin;
    const isAdmixtureSchemaResponse = (res) => {
      const target = new URL(res.url());
      return (
        target.origin === origin && target.pathname === "/v1/ops/ancestry/admixture" && res.request().method() === "GET"
      );
    };
    const isEstimateRequest = (req) => {
      const target = new URL(req.url());
      return target.origin === origin && target.pathname === "/v1/estimate" && req.method() === "POST";
    };

    const admixtureSchema = page.waitForResponse(isAdmixtureSchemaResponse);
    void admixtureSchema.catch(() => undefined);
    await page.goto(`${url}/next/task/haplogroups`);
    await (await admixtureSchema).finished();
    // #2907 C14: one shared prompt, with both lineage headings and no per-line duplicate.
    const lineage = page.getByRole("region", { name: "Lineage", exact: true });
    assert.equal(await lineage.getByText("Choose a source to see lineage results.", { exact: true }).count(), 1);
    assert.equal(await lineage.locator(".lineage .lineage-empty").count(), 0);
    assert.equal(await lineage.getByRole("heading", { level: 3 }).count(), 2);

    const source = page.getByLabel("Made from");
    const admixtureRegion = page.getByRole("region", {
      name: "Ancestral Roots (an Admixture calculator)",
      exact: true,
    });
    const kitAdmixtureSchema = page.waitForResponse(isAdmixtureSchemaResponse);
    void kitAdmixtureSchema.catch(() => undefined);
    await triggerDebouncedResponse(page, () => source.fill("/data/fixture.txt"), isEstimateRequest, 250, {
      waitForReady: async () => {
        await (await kitAdmixtureSchema).finished();
        await admixtureRegion.getByText("Checking inputs and disk space…").waitFor();
      },
    });
    await page.getByText("From a microarray, so less exact than from a genome").waitFor();
    await page.getByText("No ancestry result loaded for this source.").waitFor();
    await page
      .getByRole("region", { name: "Lineage", exact: true })
      .getByText(/Microarray RAW result files contain far fewer Y-DNA and mtDNA markers/)
      .waitFor();
    assert.equal(await page.getByRole("button", { name: /Find .*haplogroup/ }).count(), 2);
    const submitted = await submitAndAwaitGuidedJob(page, url, () =>
      page.getByRole("button", { name: "Estimate Mixture" }).and(page.locator(":enabled")).press("Enter")
    );
    assert.equal(submitted.request().postDataJSON().download, false);
    assert.equal(
      submitted.request().postDataJSON().outdir,
      undefined,
      "blank output folder must defer to the configured output directory"
    );
    await page.getByRole("link", { name: "View job" }).waitFor();
    await page.getByRole("cell", { name: "70%–90%" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    // #2907 C15: mixed results keep the interval column and each missing interval value.
    await page.getByRole("columnheader", { name: "95% interval", exact: true }).waitFor();
    const missingInterval = page
      .locator(".guided-proportions tbody tr")
      .filter({
        has: page.getByRole("cell", { name: "20%", exact: true }), // locator-guard: dynamic — fixture share
      })
      .locator("td")
      .nth(1);
    assert.equal(await missingInterval.innerText(), "Not reported");
    await page.getByRole("columnheader", { name: "Carried most by" }).waitFor();
    await page.getByText("Synthetic sample result").waitFor();
    await page.getByText("The interval shows uncertainty in the estimated share.").waitFor();
    assert.equal(await page.getByRole("radio", { name: "Sub-continental" }).count(), 1);
    await page
      .getByRole("region", { name: "Ancestral Roots (an Admixture calculator)", exact: true })
      .getByText("From a microarray:")
      .waitFor();
    await page
      .getByRole("region", { name: "Reference evidence and confidence" })
      .getByText(/No reference-evidence breakdown/)
      .waitFor();
    await mkdir(output, { recursive: true });
    await capture(page, "ancestry-alex");

    await source.fill("/data/fixture.bcf");
    await page.getByRole("button", { name: "Find Y-DNA haplogroup" }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Find mtDNA haplogroup" }).count(), 0);
    await admixtureRegion.getByText("Checking availability…").waitFor({ state: "hidden" });
    const cramAdmixtureSchema = page.waitForResponse(isAdmixtureSchemaResponse);
    void cramAdmixtureSchema.catch(() => undefined);
    await triggerDebouncedResponse(
      page,
      () => source.fill("/data/fixture.cram"),
      (req) =>
        isEstimateRequest(req) &&
        req.postDataJSON()?.op === "ancestry/admixture" &&
        req.postDataJSON()?.params?.input === "/data/fixture.cram",
      250,
      {
        waitForReady: async () => {
          await (await cramAdmixtureSchema).finished();
          await admixtureRegion.getByText("Checking inputs and disk space…").waitFor();
        },
      }
    );
    await page.getByRole("button", { name: "Find mtDNA haplogroup" }).waitFor();
    assert.equal(await page.getByRole("table").count(), 0);
    await submitAndAwaitGuidedJob(page, url, () => page.getByRole("button", { name: "Estimate Mixture" }).click());
    const detailGroup = page.getByRole("group", { name: "Level of detail" });
    await detailGroup.getByRole("radio", { name: "Continental", exact: true }).press("ArrowRight");
    assert.equal(await detailGroup.getByRole("radio", { name: "Sub-continental" }).isChecked(), true);
    await page.getByRole("rowheader", { name: "Component C", exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
    await detailGroup.getByRole("radio", { name: "Sub-continental" }).press("ArrowRight");
    assert.equal(await detailGroup.getByRole("radio", { name: "Regions" }).isChecked(), true);
    await page.getByRole("rowheader", { name: "Region E", exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
    assert.equal(await page.getByRole("rowheader", { name: "version", exact: true }).count(), 0); // locator-guard: dynamic — fixture metadata must not render as a row
    await detailGroup.getByRole("radio", { name: "Regions" }).press("ArrowLeft");
    await capture(page, "ancestry");

    const library = await (await fetch(`${url}/v1/library`)).json();
    const assigned = library.people.find((person) =>
      person.files.some((file) => file.status === "ready" && file.tag === "BAM" && file.path.startsWith("/"))
    );
    await page.goto(`${url}/next/task/haplogroups/${slugFor(assigned.id)}`);
    await page.getByRole("heading", { name: `Ancestry and lineage for ${assigned.name}` }).waitFor();
    assert.equal(await page.getByRole("textbox", { name: "Local file path" }).count(), 0);
    await page.getByRole("link", { name: "Use a different file" }).click();
    await page.getByRole("heading", { name: "Ancestry and lineage", exact: true }).waitFor();
    await page.goto(`${url}/next/task/haplogroups/not-in-library`);
    await page.getByText("This person isn’t available in the library.").waitFor();
    assert.equal(await source.count(), 0);
    assert.deepEqual(outbound, []);
  }
);

test("#2301: guided Y-STR preflight and submission accept only schema fields", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, SHARED_PREVIEW_ARGS);
  const origin = new URL(url).origin;
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.goto(`${url}/next/task/haplogroups`);
  await page.getByRole("textbox", { name: "Made from" }).fill("/data/fixture.bam");

  await page.getByText("All options", { exact: true }).click();
  // The preview validates estimate and submission payloads against the generated CLI catalog.
  const defaultEstimate = await triggerDebouncedResponse(
    page,
    () => page.getByLabel("Choose what to do").selectOption("lineage/y-str"),
    (request) => {
      const target = new URL(request.url());
      return (
        target.origin === origin &&
        target.pathname === "/v1/estimate" &&
        request.method() === "POST" &&
        request.postDataJSON()?.op === "lineage/y-str"
      );
    },
    250,
    {
      waitForReady: () => page.locator("details.task-options").getByText("Checking inputs and disk space…").waitFor(),
    }
  );
  assert.equal(defaultEstimate.ok(), true, await defaultEstimate.text());
  assert.equal(defaultEstimate.request().postDataJSON().params.outdir, undefined);
  assert.match(defaultEstimate.request().headers()["x-wgse-job-id"], /^[a-f0-9-]{36}$/);
  const estimate = await triggerDebouncedResponse(
    page,
    () => page.getByRole("textbox", { name: "Output folder", exact: true }).fill("/chosen"),
    (request) => {
      const target = new URL(request.url());
      return (
        target.origin === origin &&
        target.pathname === "/v1/estimate" &&
        request.method() === "POST" &&
        request.postDataJSON()?.params.outdir?.startsWith("/chosen/ancestry-")
      );
    },
    250
  );
  assert.equal(estimate.ok(), true, await estimate.text());
  const submittedPromise = page.waitForResponse((response) => {
    const target = new URL(response.url());
    return (
      target.origin === origin && target.pathname === "/v1/ops/lineage/y-str" && response.request().method() === "POST"
    );
  });
  void submittedPromise.catch(() => undefined);
  await page.getByRole("button", { name: "Read Y-STR markers" }).click();
  const submitted = await submittedPromise;
  assert.equal(submitted.ok(), true, await submitted.text());
  const params = submitted.request().postDataJSON();
  assert.deepEqual(params, estimate.request().postDataJSON().params);
  assert.equal(params.input, "/data/fixture.bam");
  assert.equal(params.network, "off");
  assert.equal(params.outdir, `/chosen/ancestry-${submitted.request().headers()["x-wgse-job-id"]}`);
});

test(
  "#1992: a kit shows recorded component populations and opens scoped index repair for the blocked BAM",
  { timeout: 30_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    page.setDefaultTimeout(10_000);
    await page.clock.install();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "alex",
              name: "Alex",
              files: [
                {
                  id: "bam",
                  location: "/data/alex.bam",
                  name: "alex.bam",
                  kind: "BAM",
                  size_bytes: 300,
                  status: "ready",
                  readiness: { index: "missing" },
                },
                {
                  id: "kit",
                  location: "/data/alex.txt",
                  name: "alex.txt",
                  kind: "RAW",
                  size_bytes: 200,
                  status: "ready",
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    const saved = { id: "kit-ancestry", op: "ancestry/admixture", status: "succeeded" };
    await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [saved] } }));
    await page.route("**/v1/jobs/kit-ancestry", (route) =>
      route.fulfill({
        json: {
          ...saved,
          result: {
            metrics: { ancestry_k7_fixture_component: 1, synthetic_preview: true },
            details: { reference_populations: { ancestry_k7_fixture_component: ["Fixture population"] } },
          },
        },
      })
    );
    await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor("alex")}/${slugFor("kit")}`, {
      ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Alex" }).waitFor(),
    });
    await page
      .getByRole("row", { name: /fixture component/i })
      .getByRole("cell", { name: "Fixture population" }) // locator-guard: dynamic — fixture result value
      .waitFor();
    // #2907 C15: no intervals means one explanation and no empty interval column/cells.
    assert.equal(await page.getByText("This result does not report confidence intervals.", { exact: true }).count(), 1);
    assert.equal(await page.getByRole("columnheader", { name: "95% interval", exact: true }).count(), 0);
    assert.deepEqual(
      (await page.locator(".guided-proportions").getByRole("columnheader").allTextContents()).map((label) =>
        label.trim()
      ),
      ["Component", "Share", "Carried most by"]
    );
    assert.equal(
      await page.locator(".guided-proportions").getByRole("cell", { name: "Not reported", exact: true }).count(),
      0
    );
    assert.equal(await page.getByRole("button", { name: "Use BAM for lineage" }).count(), 0);
    await page.getByRole("link", { name: "Fix the genome" }).click();
    await page.waitForURL(/\/next\/task\/check\/alex-[0-9a-z]{6}\/[^/?#]+\?tool=sort-index&op=reads%2Findex$/);
  }
);

test("a completed lineage job excluded by source lookup remains in Jobs", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, SHARED_PREVIEW_ARGS);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  const input = "/data/Alice/mixed.bam";
  const op = "lineage/mt";
  const id = "mixed-lineage";
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [{ id: "mixed", location: input, name: "mixed.bam", kind: "BAM", size_bytes: 300, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route(`**/v1/ops/${op}`, (route) =>
    route.fulfill({
      json:
        route.request().method() === "GET"
          ? {
              kind: "job",
              summary: "Fixture operation",
              certification: "Tested",
              command: "fixture",
              op,
              params: { properties: {} },
            }
          : { id },
    })
  );
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  await page.route(`**/v1/jobs/${id}`, (route) =>
    route.fulfill({
      json: {
        id,
        op,
        status: "succeeded",
        result: { metrics: { haplogroup: "H1a1" } },
      },
    })
  );

  await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor("alice")}/${slugFor("mixed")}`, {
    ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Alice" }).waitFor(),
  });
  const maternal = page.getByRole("heading", { name: /Maternal line/ }).locator("..");
  await maternal.getByText("No saved lineage result matches this source.").waitFor();
  await maternal.getByRole("button", { name: "Find mtDNA haplogroup" }).click();
  await maternal.getByText("succeeded", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
  await maternal.getByText("No saved lineage result matches this source.").waitFor();
  assert.equal(await maternal.getByText("H1a1", { exact: true }).count(), 0); // locator-guard: dynamic — fixture result value
  assert.equal(await maternal.getByRole("link", { name: "View job" }).getAttribute("href"), `/next/jobs/${id}`);
});

test("#2091: a missing index blocks new tasks, not verified saved lineage", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, SHARED_PREVIEW_ARGS);
  const page = await (await launchBrowser(t)).newPage();
  await page.clock.install();
  const op = "lineage/y";
  const id = "verified-lineage";
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [
              {
                id: "reads",
                location: "/private/alice/sample.bam",
                name: "sample.bam",
                kind: "BAM",
                size_bytes: 300,
                status: "ready",
                folder: "alice",
                origin: "lab",
                readiness: { index: "missing" },
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/jobs?source=*", (route) =>
    route.fulfill({ json: { jobs: [{ id, op, status: "succeeded" }] } })
  );
  await page.route(`**/v1/jobs/${id}`, (route) =>
    route.fulfill({
      json: {
        id,
        op,
        status: "succeeded",
        result: {
          metrics: {
            haplogroup: "J-ZS241",
            haplogroup_marker: "ZS241",
            qc_score: 0.9,
            path_derived_markers: 10,
            path_ancestral_markers: 2,
            qc1_score: 1,
          },
          outputs: [{ path: "/private/alice/lineage.json" }],
        },
      },
    })
  );
  await gotoAndLoadSavedResults(page, `${url}/next/people/${slugFor("alice")}`);
  await page
    .getByRole("region", { name: "Ancestry and lineage results" })
    .getByText("J-ZS241", { exact: true })
    .waitFor();
  const result = page.getByRole("row").filter({ hasText: "J-ZS241" });
  await result.getByText("Marker: ZS241").waitFor();
  await result.getByText("Few supporting markers").waitFor();
  assert.doesNotMatch(await result.innerText(), /Reported quality|Conflicting markers|Supported by|QC1/);
  assert.equal(await result.getByText("lineage.json", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename
  assert.equal(await page.getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true }).count(), 0);
  await page.locator("main").getByText("alice", { exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  assert.equal(await page.locator("main").getByText("/private/alice", { exact: false }).count(), 0); // locator-guard: dynamic — fixture path
});

test("#2102: prefer attributable Y results and keep a forced call visible", { timeout: 90_000 }, async (t) => {
  const url = await startPreview(t, SHARED_PREVIEW_ARGS);
  const browser = await launchBrowser(t);
  const female = { value: "Female", method: "chrX/chrY depth", confidence: "medium", declared: false };
  const male = { ...female, value: "Male" };
  const unknown = { value: "Unknown", method: "files disagree about sample sex", confidence: "low", declared: false };
  const excluded = ["B", "G", "K-Y28299", "O-123", "R-1234", "Q-5678", "I-11111", "E-567891", "N-789101"];
  const longCall = `BT*(x${excluded.join(",")})`;
  const file = (id, evidence, kind = "BAM") => ({
    id,
    location: `/data/${id}.${kind.toLowerCase()}`,
    name: `${id}.${kind.toLowerCase()}`,
    kind,
    size_bytes: 300,
    status: "ready",
    sex_evidence: evidence,
    observed_sex: evidence,
    y_sex_evidence: evidence,
  });
  const peoplePayload = {
    people: [
      { id: "alice", name: "Alice", sex_evidence: female, files: [file("sample", female)] },
      {
        id: "other",
        name: "Other",
        sex_evidence: unknown,
        files: [file("uncertain", unknown), file("discordant", female)],
      },
      { id: "dad", name: "Dad", sex_evidence: male, files: [file("family", unknown, "VCF"), file("dad", male)] },
    ],
    unassigned: [],
    version: "a".repeat(64),
  };
  const yOp = { op: "lineage/y", kind: "job", summary: "Find Y haplogroup" };
  let submittedForce = false;
  const saved = new Map([
    ["old-y", { path: "/data/sample.bam", haplogroup: longCall, finished: "2026-01-01" }],
    ["basal-y", { path: "/data/uncertain.bam", haplogroup: longCall, finished: "2026-01-01" }],
    ["family-y", { path: "/data/family.vcf", haplogroup: "R-M269", finished: "2026-01-02", multi: true }],
    ["dad-y", { path: "/data/dad.bam", haplogroup: "R1b-L21", finished: "2026-01-01" }],
  ]);
  const jobRecord = (id, info) => ({
    id,
    op: yOp.op,
    status: "succeeded",
    finished: info.finished,
    ...(info.force ? { y_sex_override: true } : {}),
    result: { metrics: { haplogroup: info.haplogroup, qc_score: 1, ...(info.multi ? { vcf_multisample: true } : {}) } },
  });
  const forced = Promise.withResolvers();
  const forceNote = "Run with Force (sex check overridden)";

  async function withFixturePage(fn) {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    try {
      page.setDefaultTimeout(20_000);
      await page.clock.install();
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      });
      await page.route("**/v1/library?include_unlisted=1", (route) => route.fulfill({ json: peoplePayload }));
      await page.route("**/v1/jobs?source=*", (route) => {
        const source = new URL(route.request().url()).searchParams.get("source");
        const jobs = [...saved].filter(([, info]) => info.path === source).map(([id, info]) => jobRecord(id, info));
        return route.fulfill({ json: { jobs } });
      });
      await page.route(
        ({ pathname }) => /\/(?:v1|api\/next)\/jobs\/(?:old|basal|family|dad|forced)-y$/.test(pathname),
        (route) => {
          const id = new URL(route.request().url()).pathname.split("/").at(-1);
          return route.fulfill({ json: jobRecord(id, saved.get(id)) });
        }
      );
      await page.route("**/v1/ops", (route) =>
        route.fulfill({
          json: {
            ops: [
              yOp,
              { op: "lineage/mt", kind: "job", summary: "Find mtDNA haplogroup" },
              { op: "library/facts/set", kind: "query", summary: "Save sample facts" },
            ],
          },
        })
      );
      await page.route(/\/v1\/ops\/lineage\/(?:y|mt)$/, (route) => {
        if (route.request().method() === "POST") {
          assert.equal(route.request().postDataJSON().force, true);
          submittedForce = true;
          saved.set("forced-y", {
            path: "/data/sample.bam",
            haplogroup: "I-M253",
            finished: "2026-01-03",
            force: true,
          });
          return route.fulfill({ status: 202, json: { id: "forced-y" } });
        }
        return route.fulfill({
          json: {
            kind: "job",
            summary: "Fixture operation",
            certification: "Tested",
            command: "fixture",
            ...yOp,
            op: new URL(route.request().url()).pathname.replace("/v1/ops/", ""),
            params: {
              properties: {
                input: { type: "string", format: "path" },
                force: {
                  type: "boolean",
                  "x-ui-label": "Force",
                  "x-ui-advanced": true,
                },
              },
              required: ["input"],
            },
          },
        });
      });
      await page.route("**/v1/estimate", (route) => {
        const params = route.request().postDataJSON().params;
        if (params.force) forced.resolve(params);
        return route.fulfill({
          json: {
            ready: true,
            diagnostics: params.force
              ? [{ code: "y_sex_forced", severity: "warning", message: "Continuing because --force was set." }]
              : [],
            steps: [],
            uncertainty: [],
            output_bytes: null,
            memory_bytes: null,
          },
        });
      });
      return await fn(page);
    } finally {
      await page.close();
    }
  }

  async function gotoWithSavedResults(page, href, options) {
    await gotoAndLoadSavedResults(page, href, options);
  }

  await runConcurrent([
    // Alice flow: initial person page -> unavailable lineage -> forced override -> post-force person & Library views.
    (async () => {
      await withFixturePage(async (page) => {
        await gotoWithSavedResults(page, `${url}/next/people/${slugFor("alice")}`, { waitUntil: "domcontentloaded" });
        await page.locator(".person-sex-fact").getByText("Female", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        await page.getByRole("button", { name: "Sample sex source", exact: true }).click();
        await page.getByRole("tooltip").getByText("from chrX/chrY depth", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        await page.keyboard.press("Escape");
        const history = page.getByRole("region", { name: "Ancestry and lineage results" });
        // Saved Y-DNA result is always shown alongside its sex-mismatch context notice (#2652).
        await history.getByText(`BT* (excluding ${excluded.length} subclades)`, { exact: true }).waitFor();
        await history.getByText(/Not meaningful: no Y chromosome detected/).waitFor();
        assert.equal(
          await history.getByRole("link", { name: "View result", exact: true }).getAttribute("href"),
          "/next/jobs/old-y"
        );
        assert.equal(await page.locator(".person-sex-details").count(), 0);
        assert.equal(await page.getByText("Sex evidence by file", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 removed disclosure text must remain absent
        await page.getByRole("button", { name: "Person settings", exact: true }).click();
        const correction = page.getByRole("menuitem", { name: "Correct sample sex" });
        await correction.click();
        await page.getByRole("heading", { level: 1, name: "Sample sex and platform", exact: true }).waitFor();
        assert.equal(new URL(page.url()).searchParams.get("op"), "library/facts/set");

        await gotoWithSavedResults(page, `${url}/next/task/haplogroups/${slugFor("alice")}/${slugFor("sample")}`, {
          ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Alice" }).waitFor(),
        });
        const lineage = page.getByRole("region", { name: "Lineage", exact: true });
        await lineage.getByText(`BT* (excluding ${excluded.length} subclades)`, { exact: true }).waitFor();
        await lineage.getByText(/not meaningful: no Y chromosome detected.*chrX\/chrY depth/i).waitFor();
        await lineage.getByRole("link", { name: "View saved lineage result", exact: true }).waitFor();
        assert.equal(await lineage.getByRole("button", { name: "Find Y-DNA haplogroup" }).count(), 0);
        await lineage.getByRole("button", { name: "Use mtDNA instead" }).click();
        assert.equal(
          await lineage
            .getByRole("heading", { name: /Maternal line/ })
            .evaluate((heading) => heading === document.activeElement),
          true
        );
        await lineage.getByRole("button", { name: "Find mtDNA haplogroup", disabled: false }).waitFor();
        await page.getByText("Y-STR markers unavailable", { exact: true }).waitFor();
        assert.equal(await page.getByRole("link", { name: /Y-STR markers/ }).count(), 0);
        await mkdir(output, { recursive: true });
        await capture(page, "2102-y-dna-unavailable");

        await page.goto(`${url}/next/task/haplogroups/${slugFor("alice")}/${slugFor("sample")}?tool=y-haplogroup`);
        await page.getByText("Y-DNA analysis is unavailable", { exact: true }).waitFor();
        assert.equal(await page.getByRole("button", { name: "Check inputs" }).isDisabled(), true);
        await page.getByText("More options", { exact: true }).click();
        await triggerDebouncedResponse(
          page,
          () => page.getByRole("combobox", { name: /Bypass the female-sample safeguard/ }).selectOption("true"),
          (req) =>
            new URL(req.url()).pathname === "/v1/estimate" &&
            req.method() === "POST" &&
            req.postDataJSON()?.params?.force === true,
          400
        );
        assert.equal((await forced.promise).input, "/data/sample.bam");
        await page.getByText("Continuing because --force was set.", { exact: true }).waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
        assert.equal(submittedForce, false);
        await page.getByRole("button", { name: "Find Y haplogroup", disabled: false }).click();
        const strip = page.getByRole("region", { name: "Tool actions" });
        await strip.getByText("I-M253", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        await strip.getByText(forceNote, { exact: true }).waitFor();
        assert.equal(await strip.getByText(/Not meaningful/).count(), 0);
      });

      await runConcurrent([
        withFixturePage(async (page) => {
          await gotoWithSavedResults(page, `${url}/next/people/${slugFor("alice")}`);
          const history = page.getByRole("region", { name: "Ancestry and lineage results" });
          await history.getByText("I-M253", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
          await history.getByText(forceNote, { exact: true }).waitFor();
        }),
        withFixturePage(async (page) => {
          await gotoWithSavedResults(page, `${url}/next/`);
          const library = page.getByRole("table", { name: "Library", exact: true });
          const libraryRow = (name) =>
            library.getByRole("row").filter({ has: page.getByRole("link", { name, exact: true }) });
          await libraryRow("Dad").getByText("R1b-L21", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
          await libraryRow("Alice").getByText("I-M253", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
          await libraryRow("Alice").getByText(forceNote, { exact: true }).waitFor();
          assert.equal(await library.getByText(/Not attributed/).count(), 0);
          await capture(page, "2102-y-dna-forced");
        }),
      ]);
    })(),
    // Independent Dad & Other checks run concurrently in isolated pages.
    withFixturePage(async (page) => {
      await gotoWithSavedResults(page, `${url}/next/people/${slugFor("dad")}`);
      const history = page.getByRole("region", { name: "Ancestry and lineage results" });
      await history.getByText("R1b-L21", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
      assert.equal(await history.getByText(/Not attributed/).count(), 0);

      await gotoWithSavedResults(page, `${url}/next/task/haplogroups/${slugFor("other")}/${slugFor("uncertain")}`, {
        ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Other" }).waitFor(),
      });
      const lineage = page.getByRole("region", { name: "Lineage", exact: true });
      await lineage.getByText(`BT* (excluding ${excluded.length} subclades)`, { exact: true }).waitFor();
      await lineage.getByText("Low confidence: basal call").waitFor();
      await lineage.getByText("Excluded subclades", { exact: true }).click();
      await lineage.getByText(excluded.join(", "), { exact: true }).waitFor();

      await page.goto(`${url}/next/task/haplogroups/${slugFor("other")}/${slugFor("discordant")}?tool=y-haplogroup`);
      await page.getByText("Y-DNA analysis is unavailable", { exact: true }).waitFor();
    }),
  ]);
});

test(
  "#2171: Y and mtDNA results show user-clicked YFull and HRAS links with encoded haplogroups and no background fetch",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const jobsById = {
      "y-res": {
        id: "y-res",
        op: "lineage/y",
        status: "succeeded",
        result: { metrics: { haplogroup: "R1b1", haplogroup_marker: "M-leaf", qc_score: 1 } },
      },
      "y-fallback": {
        id: "y-fallback",
        op: "lineage/y",
        status: "succeeded",
        result: { metrics: { haplogroup: "J-ZS241", haplogroup_marker: "NA", qc_score: 1 } },
      },
      "mt-res": {
        id: "mt-res",
        op: "lineage/mt",
        status: "succeeded",
        result: { metrics: { haplogroup: "H1a+152", haplogroup_quality: 0.99 } },
      },
      "unknown-res": {
        id: "unknown-res",
        op: "lineage/y",
        status: "succeeded",
        result: { metrics: { haplogroup: "Unknown" } },
      },
    };

    async function assertDisclosure(button, expected) {
      // Re-resolve the locator if the saved result replaces the button during the read.
      await expect
        .poll(() =>
          button.evaluate((element) => {
            const describedBy = element.getAttribute("aria-describedby");
            return {
              title: element.getAttribute("title"),
              description: describedBy
                ? element.ownerDocument.getElementById(describedBy)?.textContent?.trim()
                : undefined,
            };
          })
        )
        .toEqual({ title: expected, description: expected });
    }

    async function withLinkPage(fn) {
      const opened = [];
      const unexpectedExternal = [];
      const page = await browser.newPage();
      try {
        await page.clock.install();
        await page.addInitScript(() => {
          globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
        });
        page.on("request", (request) => {
          const target = request.url();
          try {
            const { hostname } = new URL(target);
            if (
              hostname === "www.yfull.com" ||
              hostname === "yfull.com" ||
              hostname === "hras.yseq.net" ||
              hostname === "discover.familytreedna.com"
            ) {
              unexpectedExternal.push(target);
            }
          } catch {
            // Ignore unparseable request URLs.
          }
        });
        await page.route("**/api/docs/open", async (route) => {
          const payload = route.request().postDataJSON();
          opened.push(payload?.url);
          await route.fulfill({ json: { ok: true } });
        });
        await page.route("**/v1/library?include_unlisted=1", (route) =>
          route.fulfill({
            json: {
              people: [
                {
                  id: "reginald",
                  name: "Reginald",
                  files: [
                    {
                      id: "genome",
                      location: "/data/reginald.cram",
                      name: "reginald.cram",
                      kind: "CRAM",
                      size_bytes: 500,
                      status: "ready",
                    },
                    {
                      id: "empty",
                      location: "/data/empty.cram",
                      name: "empty.cram",
                      kind: "CRAM",
                      size_bytes: 500,
                      status: "ready",
                    },
                  ],
                },
              ],
              unassigned: [],
            },
          })
        );
        await page.route("**/v1/jobs?source=*", (route) => {
          const source = new URL(route.request().url()).searchParams.get("source");
          const jobs =
            source === "/data/reginald.cram"
              ? [
                  { id: "y-res", op: "lineage/y", status: "succeeded" },
                  { id: "mt-res", op: "lineage/mt", status: "succeeded" },
                ]
              : [{ id: "unknown-res", op: "lineage/y", status: "succeeded" }];
          return route.fulfill({ json: { jobs } });
        });
        await page.route(/\/v1\/jobs\/(y-res|y-fallback|mt-res|unknown-res)$/, (route) => {
          const id = route.request().url().split("/").at(-1);
          return route.fulfill({ json: jobsById[id] });
        });
        await page.route(/\/api\/next\/jobs\/(y-res|y-fallback|mt-res|unknown-res)\?connect=1$/, (route) => {
          const id = route.request().url().split("/").at(-1).split("?")[0];
          return route.fulfill({ json: jobsById[id] });
        });
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
        const clickExternal = async (button) => {
          const reply = page.waitForResponse(
            (res) => new URL(res.url()).pathname === "/api/docs/open" && res.request().method() === "POST"
          );
          void reply.catch(() => undefined);
          await button.click();
          await (await reply).finished();
        };
        await fn({ page, opened, unexpectedExternal, clickExternal });
        assert.deepEqual(unexpectedExternal, []);
      } finally {
        await page.close();
      }
    }

    await runConcurrent([
      // Guided Ancestry view displays long-form Y haplogroup (R1b1) while links prefer
      // the terminal marker (M-leaf), disclose destination + data before click, and fetch nothing until clicked.
      withLinkPage(async ({ page, opened, unexpectedExternal, clickExternal }) => {
        await gotoAndLoadSavedResults(
          page,
          `${url}/next/task/haplogroups/${slugFor("reginald")}/${slugFor("genome")}`,
          {
            ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Reginald" }).waitFor(),
          }
        );
        await page.getByText("R1b1", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        const yGroup = page.getByRole("group", { name: "External links for R1b1" });
        const mtGroup = page.getByRole("group", { name: "External links for H1a+152" });
        const yYfull = yGroup.getByRole("button", { name: "YFull", exact: true });
        const yHras = yGroup.getByRole("button", { name: "HRAS", exact: true });
        const yFtdna = yGroup.getByRole("button", { name: "FTDNA", exact: true });
        const mtPhylotree = mtGroup.getByRole("button", { name: "PhyloTree", exact: true }); // locator-guard: dynamic — lineage service name
        const mtHras = mtGroup.getByRole("button", { name: "HRAS", exact: true });
        const mtFtdna = mtGroup.getByRole("button", { name: "FTDNA", exact: true });
        await yYfull.waitFor();
        await mtHras.waitFor();
        await assertDisclosure(yYfull, "Opens www.yfull.com (YTree) with haplogroup R1b1");
        await assertDisclosure(yHras, "Opens hras.yseq.net with haplogroup R1b1");
        await assertDisclosure(yFtdna, "Opens discover.familytreedna.com (Y-DNA) with haplogroup M-leaf");
        await assertDisclosure(mtPhylotree, "PhyloTree Build 17 (H1a+152)");
        await assertDisclosure(mtHras, "Opens hras.yseq.net with haplogroup H1a+152");
        await assertDisclosure(mtFtdna, "Opens discover.familytreedna.com (mtDNA) with haplogroup H1a+152");
        assert.deepEqual(opened, []);
        assert.deepEqual(unexpectedExternal, []);

        await clickExternal(yYfull);
        await clickExternal(yHras);
        await clickExternal(yFtdna);
        await clickExternal(mtPhylotree);
        await clickExternal(mtHras);
        await clickExternal(mtFtdna);
        assert.deepEqual(opened, [
          "https://www.yfull.com/tree/R1b1/",
          "https://hras.yseq.net/?dna_type=y&hg=R1b1",
          "https://discover.familytreedna.com/y-dna/M-leaf/classic",
          "https://www.phylotree.org/tree/R0.htm",
          "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152",
          "https://discover.familytreedna.com/mtdna/H1a%2B152/classic",
        ]);
      }),
      // Unknown/missing haplogroups render no external links.
      withLinkPage(async ({ page }) => {
        await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor("reginald")}/${slugFor("empty")}`, {
          ready: () => page.getByRole("heading", { name: /Paternal line/ }).waitFor(),
        });
        assert.equal(await page.getByRole("button", { name: "YFull", exact: true }).count(), 0);
        assert.equal(await page.getByRole("button", { name: "HRAS", exact: true }).count(), 0);
        assert.equal(await page.getByRole("button", { name: "FTDNA", exact: true }).count(), 0);
      }),
      // Job result page for Y without a valid marker falls back to metrics.haplogroup.
      withLinkPage(async ({ page, opened, clickExternal }) => {
        await page.goto(`${url}/next/jobs/y-fallback`);
        const ySaved = page.getByRole("region", { name: "Saved Y haplogroup" });
        await ySaved.getByText("J-ZS241", { exact: true }).waitFor();
        const yFallbackHras = ySaved.getByRole("button", { name: "HRAS", exact: true });
        await assertDisclosure(yFallbackHras, "Opens hras.yseq.net with haplogroup J-ZS241");
        await clickExternal(ySaved.getByRole("button", { name: "YFull", exact: true }));
        await clickExternal(yFallbackHras);
        assert.deepEqual(opened, [
          "https://www.yfull.com/tree/J-ZS241/",
          "https://hras.yseq.net/?dna_type=y&hg=J-ZS241",
        ]);
      }),
      // Job result page for mtDNA also shows the user-clicked links.
      withLinkPage(async ({ page, opened, clickExternal }) => {
        await page.goto(`${url}/next/jobs/mt-res`);
        const mtSaved = page.getByRole("region", { name: "Saved mtDNA haplogroup" });
        await mtSaved.getByText("H1a+152", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        await clickExternal(mtSaved.getByRole("button", { name: "PhyloTree", exact: true })); // locator-guard: dynamic — lineage service name
        await clickExternal(mtSaved.getByRole("button", { name: "HRAS", exact: true }));
        assert.deepEqual(opened, [
          "https://www.phylotree.org/tree/R0.htm",
          "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152",
        ]);
      }),
    ]);
  }
);

test(
  "#2285: unknown or zero run estimates render nothing, and known estimates render once per action without Recheck buttons",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const unknownEstimate = {
      ready: true,
      diagnostics: [],
      steps: [],
      output_bytes: 0,
      temp_bytes: 0,
      memory_bytes: 0,
      download_bytes: null,
      wall_time_class: null,
      disk: [],
      uncertainty: [],
    };
    const knownEstimate = {
      ready: true,
      diagnostics: [],
      steps: [],
      output_bytes: 24_000_000,
      temp_bytes: 0,
      memory_bytes: null,
      download_bytes: null,
      wall_time_class: "under_hour",
      disk: [{ paths: ["/data"], estimated_bytes: 24_000_000, available_bytes: 50_000_000_000 }],
      uncertainty: [],
    };

    const origin = new URL(url).origin;
    const isEstimateRequest = (req) => {
      const target = new URL(req.url());
      return target.origin === origin && target.pathname === "/v1/estimate" && req.method() === "POST";
    };

    await runConcurrent([
      (async () => {
        const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
        try {
          await page.clock.install();
          let mode = "unknown";
          await page.route("**/v1/estimate", (route) =>
            route.fulfill({ json: mode === "unknown" ? unknownEstimate : knownEstimate })
          );

          // Unknown / zero estimates on Ancestry render nothing and offer no Recheck estimate buttons.
          await page.goto(`${url}/next/task/haplogroups`);
          await triggerDebouncedResponse(
            page,
            () => page.getByRole("textbox", { name: "Made from" }).fill("/data/unknown.bam"),
            isEstimateRequest,
            250,
            {
              waitForReady: () => page.getByText("Checking inputs and disk space…").nth(2).waitFor(),
            }
          );
          await page.getByRole("button", { name: "Find Y-DNA haplogroup" }).and(page.locator(":enabled")).waitFor();
          await page.getByRole("button", { name: "Find mtDNA haplogroup" }).and(page.locator(":enabled")).waitFor();
          await page.getByRole("button", { name: "Estimate Mixture" }).and(page.locator(":enabled")).waitFor();
          assert.equal(await page.locator(".estimate-summary").count(), 0);
          assert.equal(await page.getByRole("button", { name: /Recheck estimate/i }).count(), 0);
          assert.equal(await page.getByText(/0 bytes|Time: Unknown|Output: Unknown|Temporary space:/i).count(), 0);

          // Known estimates render once per action strip, omitting zero temporary space.
          mode = "known";
          await triggerDebouncedResponse(
            page,
            () => page.getByRole("textbox", { name: "Made from" }).fill("/data/known.bam"),
            isEstimateRequest,
            250,
            {
              waitForReady: () => page.getByText("Checking inputs and disk space…").nth(2).waitFor(),
            }
          );
          await page.locator(".estimate-summary").nth(2).waitFor();
          assert.equal(await page.locator(".estimate-summary").count(), 3);
          assert.equal(await page.getByRole("button", { name: /Recheck estimate/i }).count(), 0);
          for (let i = 0; i < 3; i++) {
            const text = (await page.locator(".estimate-summary").nth(i).innerText()).replace(/\s+/g, " ").trim();
            assert.match(text, /^Output: 24 MB · Time: Under an hour · Disk 50 GB available · 24 MB needed$/);
            assert.doesNotMatch(text, /Unknown|0 bytes|Temporary space/i);
          }
        } finally {
          await page.close();
        }
      })(),
      (async () => {
        const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
        try {
          await page.clock.install();
          await page.route("**/v1/estimate", (route) => route.fulfill({ json: knownEstimate }));

          // DNA-test action strip also renders nothing before a source is chosen, and exactly one estimate when known.
          await page.goto(`${url}/next/task/microarray`);
          const preview = page.getByRole("region", { name: "Output preview" });
          await preview.getByText("Check the source and settings before starting.").waitFor();
          assert.equal(await preview.locator(".estimate-summary").count(), 0);
          assert.equal(await preview.getByText(/Unknown|0 bytes|Recheck estimate/i).count(), 0);

          await triggerDebouncedResponse(
            page,
            () => page.getByRole("textbox", { name: "Made from" }).fill("/data/known.bam"),
            isEstimateRequest,
            250,
            {
              waitForReady: () => page.getByText("Checking inputs and disk space…").waitFor(),
            }
          );
          await preview.locator(".estimate-summary").waitFor();
          assert.equal(await preview.locator(".estimate-summary").count(), 1);
          assert.equal(await preview.getByRole("button", { name: /Recheck estimate/i }).count(), 0);
          assert.match(
            (await preview.locator(".estimate-summary").innerText()).replace(/\s+/g, " ").trim(),
            /^Output: 24 MB · Time: Under an hour · Disk 50 GB available · 24 MB needed$/
          );
        } finally {
          await page.close();
        }
      })(),
      (async () => {
        const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
        try {
          // Running jobs without ETA render no "Time remaining unknown" placeholder.
          await page.route("**/v1/jobs?detail=1", (route) =>
            route.fulfill({
              json: {
                jobs: [
                  {
                    id: "job-no-eta",
                    op: "qc/coverage",
                    status: "running",
                    created: "2026-01-01T10:00:00Z",
                    started: "2026-01-01T10:00:02Z",
                    progress: { stage: "sampling", message: "Sampling reads" },
                  },
                ],
              },
            })
          );
          await page.goto(`${url}/next/jobs`);
          await page.getByText("Sampling reads", { exact: true }).waitFor(); // locator-guard: dynamic — mocked job progress message
          assert.equal(await page.getByText(/Time remaining unknown/i).count(), 0);
        } finally {
          await page.close();
        }
      })(),
    ]);
  }
);

test("#2355: every region of the reference panel draws its own colour", { timeout: 90_000 }, async (t) => {
  // The panel's own table decides which regions exist; the palette is
  // generated from it, so a region added to the panel without regenerating
  // the palette shows up here as a repeated or fallback colour.
  const panel = readPanel();
  const url = await startPreview(t, SHARED_PREVIEW_ARGS);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 1600 }, colorScheme: "light" });
  page.setDefaultTimeout(10_000);
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const weights = panel.map((_, index) => 1 / (index + 1.4) ** 1.1);
  const total = weights.reduce((sum, weight) => sum + weight, 0);
  const metrics = { ancestry_regions_version: 2, ancestry_k7_european: 1, synthetic_preview: true };
  panel.forEach((region, index) => {
    metrics[`ancestry_regions_${region.slug}`] = Math.round((weights[index] / total) * 10000) / 10000;
  });
  const file = {
    id: "reads",
    location: "/data/sam.cram",
    name: "sam.cram",
    kind: "CRAM",
    size_bytes: 300,
    status: "ready",
  };
  const person = { id: "sam", name: "Sam", files: [file] };
  const summary = { id: "sam-ancestry", op: "ancestry/admixture", status: "succeeded" };
  await page.route("**/v1/library?include_unlisted=1", (route) =>
    route.fulfill({ json: { people: [person], unassigned: [] } })
  );
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [summary] } }));
  await page.route(`**/v1/jobs/${summary.id}`, (route) => route.fulfill({ json: { ...summary, result: { metrics } } }));

  await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor(person.id)}/${slugFor(file.id)}`, {
    ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Sam" }).waitFor(),
  });
  await page.getByText("Regions", { exact: true }).click();
  await page.locator(".ancestry-swatch").first().waitFor();
  const read = (selector) =>
    page
      .locator(selector)
      .evaluateAll((nodes) =>
        nodes.map((node) => node.ownerDocument.defaultView.getComputedStyle(node).backgroundColor)
      );
  const labels = await page.getByRole("rowheader").evaluateAll((nodes) => nodes.map((node) => node.textContent.trim()));
  const swatches = await read(".ancestry-swatch");
  assert.equal(swatches.length, panel.length, "every region of the panel should have a row");
  const seen = new Map();
  for (const [index, colour] of swatches.entries()) {
    assert.ok(!seen.has(colour), `${labels[index]} and ${seen.get(colour)} share ${colour}`);
    assert.notEqual(colour, "rgb(98, 98, 98)", `${labels[index]} fell back to the unknown colour`);
    seen.set(colour, labels[index]);
  }
  // The bar and the table must agree, region for region, in both themes.
  assert.deepEqual(await read(".ancestry-chart > span"), swatches);
  const directory = fileURLToPath(new URL("../../../out/ancestry-regions/", import.meta.url));
  await mkdir(directory, { recursive: true });
  await capture(page, "regions", directory);
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  assert.equal(new Set(await read(".ancestry-swatch")).size, panel.length, "the dark theme repeats a colour");
});

test(
  "#2735: lineage cards use unified hero typography, structured metadata, chip links, and aligned footers",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, colorScheme: "light" });
    page.setDefaultTimeout(10_000);
    await page.clock.install();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const file = {
      id: "byron-cram",
      location: "/data/byron.cram",
      name: "byron.cram",
      kind: "CRAM",
      size_bytes: 500,
      status: "ready",
    };
    const longFile = {
      id: "byron-long-cram",
      location: "/data/byron-long.cram",
      name: "byron-long.cram",
      kind: "CRAM",
      size_bytes: 500,
      status: "ready",
    };
    const person = { id: "byron", name: "Byron", files: [file, longFile] };
    const yJob = {
      id: "byron-y",
      op: "lineage/y",
      status: "succeeded",
      result: {
        metrics: {
          haplogroup: "R-BY3269*(xR-A10683)",
          haplogroup_marker: "BY3269",
          path_derived_markers: 530,
          path_ancestral_markers: 1,
          terminal_derived_markers: 3,
          terminal_ancestral_markers: 0,
          qc1_score: 0.99,
        },
        details: {
          tree: { name: "YFull YTree", version: "14.06.0" },
          predictions: [{ Hg: "R-BY3269*(xR-A10683)", Valid_markers: 340327 }],
        },
      },
    };
    const longYCall = "R1b1a1b1a1a2c1a1a1a1a1a1_BY3269_A10683_FT98765";
    const longYJob = {
      id: "byron-long-y",
      op: "lineage/y",
      status: "succeeded",
      result: {
        metrics: {
          haplogroup: longYCall,
          haplogroup_marker: "BY3269",
        },
      },
    };
    const mtJob = {
      id: "byron-mt",
      op: "lineage/mt",
      status: "succeeded",
      result: {
        metrics: {
          haplogroup: "H5",
          haplogroup_quality: 0.8397,
        },
      },
    };
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people: [person], unassigned: [] } })
    );
    await page.route("**/v1/jobs?source=*", (route) => {
      const source = new URL(route.request().url()).searchParams.get("source");
      const jobs =
        source === longFile.location
          ? [
              { id: longYJob.id, op: longYJob.op, status: longYJob.status },
              { id: mtJob.id, op: mtJob.op, status: mtJob.status },
            ]
          : [
              { id: yJob.id, op: yJob.op, status: yJob.status },
              { id: mtJob.id, op: mtJob.op, status: mtJob.status },
            ];
      return route.fulfill({ json: { jobs } });
    });
    await page.route(`**/v1/jobs/${yJob.id}`, (route) => route.fulfill({ json: yJob }));
    await page.route(`**/v1/jobs/${longYJob.id}`, (route) => route.fulfill({ json: longYJob }));
    await page.route(`**/v1/jobs/${mtJob.id}`, (route) => route.fulfill({ json: mtJob }));
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));

    await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor(person.id)}/${slugFor(file.id)}`, {
      ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Byron" }).waitFor(),
    });

    const lineage = page.getByRole("region", { name: "Lineage", exact: true });
    const yCard = lineage.locator('.lineage[data-line="y"]');
    const mtCard = lineage.locator('.lineage[data-line="mt"]');
    const yCall = yCard.locator(".lineage-call > strong");
    const mtCall = mtCard.locator(".lineage-call > strong");
    await yCall.waitFor();
    await mtCall.waitFor();

    // 1. Unified hero typography and semantic line accent colours (>= 4.5:1 contrast in light & dark).
    const parseRgb = (value) => value.match(/\d+/g).slice(0, 3).map(Number);
    const luminance = ([r, g, b]) => {
      const lin = (c) => {
        const s = c / 255;
        return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
    };
    const contrast = (fg, bg) => {
      const a = luminance(parseRgb(fg));
      const b = luminance(parseRgb(bg));
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    };
    for (const theme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: theme });
      await page.waitForFunction((expected) => document.documentElement.dataset.theme === expected, theme);
      const metrics = await page.evaluate(() => {
        const style = (selector) => globalThis.getComputedStyle(document.querySelector(selector));
        const surface = style(".guided-lines").backgroundColor;
        const bodyColor = style("body").color;
        const y = style('.lineage[data-line="y"] .lineage-call > strong');
        const mt = style('.lineage[data-line="mt"] .lineage-call > strong');
        return {
          surface,
          bodyColor,
          ySize: parseFloat(y.fontSize),
          yWeight: Number(y.fontWeight),
          yColor: y.color,
          mtSize: parseFloat(mt.fontSize),
          mtWeight: Number(mt.fontWeight),
          mtColor: mt.color,
        };
      });
      assert.ok(metrics.ySize >= 17, `${theme}: expected Paternal hero >= 17px, got ${metrics.ySize}`);
      assert.ok(metrics.mtSize >= 18, `${theme}: expected Maternal hero >= 18px, got ${metrics.mtSize}`);
      assert.ok(metrics.yWeight >= 700, `${theme}: expected Paternal bold weight, got ${metrics.yWeight}`);
      assert.ok(metrics.mtWeight >= 700, `${theme}: expected Maternal bold weight, got ${metrics.mtWeight}`);
      assert.notEqual(metrics.yColor, metrics.bodyColor, `${theme}: Paternal call must use accent colour`);
      assert.notEqual(metrics.mtColor, metrics.bodyColor, `${theme}: Maternal call must use accent colour`);
      assert.notEqual(metrics.yColor, metrics.mtColor, `${theme}: Paternal and Maternal must have distinct accents`);
      assert.ok(contrast(metrics.yColor, metrics.surface) >= 4.5, `${theme}: Paternal contrast below 4.5:1`);
      assert.ok(contrast(metrics.mtColor, metrics.surface) >= 4.5, `${theme}: Maternal contrast below 4.5:1`);
    }
    await page.emulateMedia({ colorScheme: "light" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");

    // 2. Two-column desktop grid with vertical divider and horizontally aligned footers.
    const layout = await page.evaluate(() => {
      const y = document.querySelector('.lineage[data-line="y"]');
      const mt = document.querySelector('.lineage[data-line="mt"]');
      const yFooter = y.querySelector(".lineage-footer");
      const mtFooter = mt.querySelector(".lineage-footer");
      const mtStyle = globalThis.getComputedStyle(mt);
      const yHeading = y.querySelector("h3").getBoundingClientRect();
      const yFirstChip = y.querySelector(".lineage-external-links .ui-button").getBoundingClientRect();
      return {
        yRect: y.getBoundingClientRect(),
        mtRect: mt.getBoundingClientRect(),
        yFooterRect: yFooter.getBoundingClientRect(),
        mtFooterRect: mtFooter.getBoundingClientRect(),
        mtBorderLeftWidth: parseFloat(mtStyle.borderLeftWidth),
        yHeadingLeft: yHeading.left,
        yFirstChipLeft: yFirstChip.left,
      };
    });
    assert.ok(layout.mtRect.left >= layout.yRect.right - 1, "expected side-by-side columns on desktop");
    assert.ok(layout.mtBorderLeftWidth >= 1, "expected vertical divider between columns on desktop");
    assert.ok(
      Math.abs(layout.yFooterRect.top - layout.mtFooterRect.top) <= 1,
      `expected aligned footers: y=${layout.yFooterRect.top}, mt=${layout.mtFooterRect.top}`
    );
    assert.ok(
      Math.abs(layout.yFirstChipLeft - layout.yHeadingLeft) <= 1,
      `expected flush-left external link chips: chip=${layout.yFirstChipLeft}, heading=${layout.yHeadingLeft}`
    );

    // 3. Structured <dl> metadata with tabular-nums and clean Marker evidence disclosure.
    assert.equal(await yCard.locator("dl.lineage-meta dt").count(), 3);
    assert.equal(await mtCard.locator("dl.lineage-meta dt").count(), 1);
    await yCard.getByText("Reported marker", { exact: true }).waitFor();
    await yCard.getByText("BY3269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
    await yCard.getByText("Valid markers across the Yleaf panel", { exact: true }).waitFor();
    await yCard.getByText("340,327", { exact: true }).waitFor(); // locator-guard: dynamic — formatted fixture count
    await yCard.getByText("YFull YTree · 14.06.0", { exact: true }).waitFor(); // locator-guard: dynamic — fixture tree version
    await mtCard.getByText("Quality score", { exact: true }).waitFor();
    await mtCard.getByText("0.8397", { exact: true }).waitFor(); // locator-guard: dynamic — fixture quality score
    assert.equal(
      await yCard
        .locator("dl.lineage-meta dd")
        .first()
        .evaluate((el) => globalThis.getComputedStyle(el).fontVariantNumeric),
      "tabular-nums"
    );
    await yCard.getByText("Marker evidence", { exact: true }).click();
    await yCard.getByText(/Supported by 530 derived markers/).waitFor();

    // 4. Footer controls: View saved lineage result + Run again reveals quiet secondary button,
    // and subgrid keeps both cards' footer top borders aligned even when footer heights differ.
    await yCard.getByRole("link", { name: "View saved lineage result", exact: true }).waitFor();
    await mtCard.getByRole("link", { name: "View saved lineage result", exact: true }).waitFor();
    await yCard.getByText("Run again", { exact: true }).click();
    const rerunButton = yCard.getByRole("button", { name: "Run lineage again", exact: true });
    await rerunButton.waitFor();
    assert.equal(
      await rerunButton.getAttribute("data-kind"),
      null,
      "Run lineage again must not use primary button style"
    );
    const expandedFooters = await page.evaluate(() => {
      const yFooter = document.querySelector('.lineage[data-line="y"] .lineage-footer');
      const mtFooter = document.querySelector('.lineage[data-line="mt"] .lineage-footer');
      const yRunBody = yFooter.querySelector(".lineage-run-body").getBoundingClientRect();
      const mtLink = mtFooter.querySelector("a.ui-button").getBoundingClientRect();
      return {
        yTop: yFooter.getBoundingClientRect().top,
        mtTop: mtFooter.getBoundingClientRect().top,
        yContentBottom: yRunBody.bottom,
        mtContentBottom: mtLink.bottom,
      };
    });
    assert.ok(
      expandedFooters.yContentBottom > expandedFooters.mtContentBottom + 20,
      "expected expanded Paternal footer content to be taller than collapsed Maternal footer"
    );
    assert.ok(
      Math.abs(expandedFooters.yTop - expandedFooters.mtTop) <= 1,
      `expected aligned footer top borders with unequal footer content: y=${expandedFooters.yTop}, mt=${expandedFooters.mtTop}`
    );

    // Capture desktop screenshots for light & dark themes, plus verify single-column mobile layout (< 700px).
    const directory = fileURLToPath(new URL("../../../out/2735-lineage/", import.meta.url));
    await mkdir(directory, { recursive: true });
    await yCard.getByText("Run again", { exact: true }).click();
    await yCard.getByText("Marker evidence", { exact: true }).click();
    await assertMainFits(page);
    await capture(page, "lineage-desktop", directory);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ colorScheme: "light" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    const mobile = await page.evaluate(() => {
      const y = document.querySelector('.lineage[data-line="y"]');
      const mt = document.querySelector('.lineage[data-line="mt"]');
      const mtStyle = globalThis.getComputedStyle(mt);
      const summaryBox = y.querySelector(".lineage-footer > .lineage-run > summary").getBoundingClientRect();
      return {
        yRect: y.getBoundingClientRect(),
        mtRect: mt.getBoundingClientRect(),
        mtBorderTopWidth: parseFloat(mtStyle.borderTopWidth),
        mtBorderLeftWidth: parseFloat(mtStyle.borderLeftWidth),
        summaryHeight: summaryBox.height,
      };
    });
    assert.ok(mobile.mtRect.top >= mobile.yRect.bottom - 1, "expected stacked single-column layout below 700px");
    assert.ok(mobile.mtBorderTopWidth >= 1, "expected horizontal divider on narrow mobile");
    assert.equal(mobile.mtBorderLeftWidth, 0, "expected no vertical divider on narrow mobile");
    assert.ok(
      mobile.summaryHeight >= 44,
      `expected Run again summary touch target >= 44px at 390px viewport, got ${mobile.summaryHeight}`
    );
    await assertMainFits(page);
    await capture(page, "lineage-mobile", directory);

    // 5. Unbroken long Y call wider than a 390px card wraps onto multiple lines without horizontal overflow.
    await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor(person.id)}/${slugFor(longFile.id)}`, {
      ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Byron" }).waitFor(),
    });
    await yCard.getByText(longYCall, { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
    const longWrap = await page.evaluate(() => {
      const card = document.querySelector('.lineage[data-line="y"]');
      const call = card.querySelector(".lineage-call > strong");
      const style = globalThis.getComputedStyle(call);
      const lineHeight = parseFloat(style.lineHeight);
      const cardRect = card.getBoundingClientRect();
      const callRect = call.getBoundingClientRect();
      return {
        singleLineHeight: lineHeight * 1.4,
        callHeight: callRect.height,
        callScrollWidth: call.scrollWidth,
        callClientWidth: call.clientWidth,
        cardScrollWidth: card.scrollWidth,
        cardClientWidth: card.clientWidth,
        callRight: callRect.right,
        cardRight: cardRect.right,
      };
    });
    assert.ok(
      longWrap.callHeight > longWrap.singleLineHeight,
      `expected unbroken long Y call to wrap onto multiple lines: height=${longWrap.callHeight}, singleLine=${longWrap.singleLineHeight}`
    );
    assert.ok(
      longWrap.callScrollWidth <= longWrap.callClientWidth,
      `expected long Y call scrollWidth <= clientWidth: ${longWrap.callScrollWidth} > ${longWrap.callClientWidth}`
    );
    assert.ok(
      longWrap.cardScrollWidth <= longWrap.cardClientWidth,
      `expected lineage card scrollWidth <= clientWidth: ${longWrap.cardScrollWidth} > ${longWrap.cardClientWidth}`
    );
    assert.ok(
      longWrap.callRight <= longWrap.cardRight + 1,
      `expected long Y call right edge inside card: ${longWrap.callRight} > ${longWrap.cardRight}`
    );
    await assertMainFits(page);
  }
);

test(
  "Ancestry bottom sections (More you can run & Reference evidence) match full-width proportions card on desktop and fit mobile",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const personId = "b".repeat(32);
    const fileId = "c".repeat(64);
    const filePath = "/data/mahyar.cram";
    const jobId = "ancestry-bottom-layout";
    const page = await browser.newPage({ viewport: { width: 1440, height: 1100 }, colorScheme: "dark" });
    try {
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      });
      await page.route("**/v1/library?include_unlisted=1", (route) =>
        route.fulfill({
          json: {
            people: [
              {
                id: personId,
                name: "Mahyar",
                files: [
                  {
                    id: fileId,
                    location: filePath,
                    name: "mahyar.cram",
                    kind: "CRAM",
                    size_bytes: 500_000_000,
                    status: "ready",
                    build: "GRCh38",
                  },
                ],
              },
            ],
            unassigned: [],
          },
        })
      );
      await page.route("**/v1/jobs?source=*", (route) =>
        route.fulfill({
          json: {
            jobs: [{ id: jobId, op: "ancestry/admixture", status: "succeeded" }],
          },
        })
      );
      await page.route(`**/v1/jobs/${jobId}`, (route) =>
        route.fulfill({
          json: {
            id: jobId,
            op: "ancestry/admixture",
            status: "succeeded",
            result: {
              metrics: {
                ancestry_k7_european: 0.468,
                ancestry_k7_middle_eastern: 0.372,
                ancestry_k7_central_and_south_asian: 0.135,
                ancestry_k7_indigenous_american: 0.025,
              },
            },
          },
        })
      );

      await gotoAndLoadSavedResults(page, `${url}/next/task/haplogroups/${slugFor(personId)}/${slugFor(fileId)}`, {
        ready: () => page.getByRole("heading", { name: "Ancestry and lineage for Mahyar" }).waitFor(),
      });
      const proportionsSheet = page.locator('[aria-labelledby="guided-proportions"] .sheet').first();
      const moreSheet = page.locator(".sheet.ancestry-next");
      const evidenceSheet = page.locator(".sheet.ancestry-evidence");
      await proportionsSheet.waitFor();
      await moreSheet.waitFor();
      await evidenceSheet.waitFor();

      const desktop = await page.evaluate(() => {
        const proportions = document.querySelector('[aria-labelledby="guided-proportions"] .sheet');
        const more = document.querySelector(".sheet.ancestry-next");
        const evidence = document.querySelector(".sheet.ancestry-evidence");
        return {
          proportions: proportions?.getBoundingClientRect().toJSON(),
          more: more?.getBoundingClientRect().toJSON(),
          evidence: evidence?.getBoundingClientRect().toJSON(),
        };
      });
      assert.ok(desktop.proportions && desktop.more && desktop.evidence);
      assert.ok(
        Math.abs(desktop.more.left - desktop.proportions.left) <= 2 &&
          Math.abs(desktop.more.right - desktop.proportions.right) <= 2,
        `expected More you can run sheet to match proportions width: more=${JSON.stringify(desktop.more)}, proportions=${JSON.stringify(desktop.proportions)}`
      );
      assert.ok(
        Math.abs(desktop.evidence.left - desktop.proportions.left) <= 2 &&
          Math.abs(desktop.evidence.right - desktop.proportions.right) <= 2,
        `expected Reference evidence sheet to match proportions width: evidence=${JSON.stringify(desktop.evidence)}, proportions=${JSON.stringify(desktop.proportions)}`
      );

      await page.setViewportSize({ width: 390, height: 844 });
      await assertMainFits(page);
    } finally {
      await page.close();
    }
  }
);

test(
  "#2735: Person Lineage links stay on one row with file/evidence Details and an Ancestral Roots note tooltip",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t, SHARED_PREVIEW_ARGS);
    const browser = await launchBrowser(t);
    const personId = "d".repeat(32);
    const fileId = "e".repeat(64);
    const filePath = "/data/reginald.cram";
    const person = {
      id: personId,
      name: "Reginald",
      files: [
        {
          id: fileId,
          location: filePath,
          name: "reginald.cram",
          kind: "CRAM",
          size_bytes: 500_000_000,
          status: "ready",
          build: "GRCh38",
        },
      ],
    };
    const jobsById = {
      "y-reginald": {
        id: "y-reginald",
        op: "lineage/y",
        status: "succeeded",
        result: {
          metrics: {
            haplogroup: "J-L26",
            haplogroup_marker: "L26",
            qc_score: 0.96,
          },
          details: { tree: { name: "ISOGG", version: "2019-2020" } },
        },
      },
      "mt-reginald": {
        id: "mt-reginald",
        op: "lineage/mt",
        status: "succeeded",
        result: {
          metrics: {
            haplogroup: "H1a+152",
            haplogroup_quality: 0.98,
          },
          details: { tree: { name: "PhyloTree", version: "17" } },
        },
      },
      "admix-reginald": {
        id: "admix-reginald",
        op: "ancestry/admixture",
        status: "succeeded",
        result: {
          metrics: {
            ancestry_k7_european: 0.468,
            ancestry_k7_middle_eastern: 0.372,
            ancestry_k7_central_and_south_asian: 0.135,
            ancestry_k7_indigenous_american: 0.025,
          },
        },
      },
    };
    const savedList = Object.values(jobsById).map(({ id, op, status }) => ({ id, op, status }));

    const withPersonFixture = async (options, fn) => {
      const page = await browser.newPage(options);
      try {
        await page.clock.install();
        await page.addInitScript(() => {
          globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
        });
        await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [person], unassigned: [] } }));
        await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: savedList } }));
        await page.route(/\/v1\/jobs\/(y-reginald|mt-reginald|admix-reginald)$/, (route) => {
          const id = route.request().url().split("/").at(-1);
          return route.fulfill({ json: jobsById[id] });
        });
        await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
        await gotoAndLoadSavedResults(page, `${url}/next/people/${slugFor(personId)}`, {
          ready: () => page.getByRole("heading", { name: "Reginald", exact: true }).waitFor(), // locator-guard: dynamic — fixture person name
        });
        await fn(page);
      } finally {
        await page.close();
      }
    };

    await runConcurrent([
      withPersonFixture({ viewport: { width: 1280, height: 860 }, colorScheme: "light" }, async (page) => {
        const summary = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
        await summary.getByText("J-L26", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
        await summary.getByText("H1a+152", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value

        // Allow 25% wider text than the local font without losing the desktop row.
        await page.addStyleTag({
          content: ".lineage-external-links .ui-button { font-size: calc(var(--fs-xs) * 1.25) !important; }",
        });
        // Lineage external links: YFull/PhyloTree / HRAS / FTDNA stay compact on ONE single row on desktop.
        for (const [hg, first] of [
          ["J-L26", "YFull"],
          ["H1a+152", "PhyloTree"],
        ]) {
          const group = summary.getByRole("group", { name: `External links for ${hg}`, exact: true }); // locator-guard: dynamic — fixture haplogroup label
          const primary = group.getByRole("button", { name: first, exact: true });
          const hras = group.getByRole("button", { name: "HRAS", exact: true });
          const ftdna = group.getByRole("button", { name: "FTDNA", exact: true });
          await primary.waitFor();
          assert.equal(await primary.evaluate((chip) => globalThis.getComputedStyle(chip).fontSize), "15px");
          const [yBox, hBox, fBox, groupBox, containerWidth] = await Promise.all([
            primary.boundingBox(),
            hras.boundingBox(),
            ftdna.boundingBox(),
            group.boundingBox(),
            group.evaluate((links) => links.parentElement.getBoundingClientRect().width),
          ]);
          assert.ok(yBox && hBox && fBox && groupBox, `Expected measurable external link chips for ${hg}`);
          assert.ok(
            Math.abs(yBox.y - hBox.y) <= 2 && Math.abs(yBox.y - fBox.y) <= 2,
            `Expected all 3 external link chips for ${hg} on one row: ${first}=${yBox.y}, hras=${hBox.y}, ftdna=${fBox.y}; ` +
              `widths: group=${groupBox.width}, container=${containerWidth}, chips=${yBox.width}/${hBox.width}/${fBox.width}`
          );
          assert.ok(fBox.x + fBox.width <= groupBox.x + groupBox.width, "Chips fit their column");
        }
        await assertMainFits(page);
        await mkdir(output, { recursive: true });
        await page.screenshot({ path: `${output}/chips-1280-light-wide.png`, fullPage: true });

        // Lineage "From <filename>" and evidence are hidden inside Details disclosures until clicked.
        const lineageSheet = summary.locator("dl.sheet.lineage");
        const lineageDetails = lineageSheet.locator("details.summary-details");
        assert.equal(await lineageDetails.count(), 2);
        const yDetails = lineageDetails.nth(0);
        const mtDetails = lineageDetails.nth(1);
        assert.equal(await yDetails.getByRole("link", { name: "reginald.cram", exact: true }).isVisible(), false); // locator-guard: dynamic — fixture filename
        assert.equal(await yDetails.getByText(/ISOGG · 2019-2020/).isVisible(), false);
        assert.equal(await mtDetails.getByText(/PhyloTree · 17/).isVisible(), false);

        await yDetails.locator("summary").click();
        await yDetails.getByRole("link", { name: "reginald.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
        await yDetails.getByText(/ISOGG · 2019-2020 · Marker: L26/).waitFor();
        await mtDetails.locator("summary").click();
        await mtDetails.getByText(/PhyloTree · 17/).waitFor();

        // #2907 ann-9aeca16a moves only the ancestry disclaimer/source into an info tooltip.
        const ancestryBody = summary.locator(".ancestry-body");
        await ancestryBody.getByRole("list", { name: "Largest reported components", exact: true }).waitFor();
        assert.equal(await ancestryBody.locator("details.summary-details").count(), 0);
        const ancestryInfo = summary.getByRole("button", {
          name: "About these ancestry estimates",
          exact: true,
        });
        assert.equal(await summary.getByRole("tooltip").count(), 0);
        await ancestryInfo.click();
        const ancestryNote = summary.getByRole("tooltip");
        await ancestryNote.waitFor();
        assert.equal(
          (await ancestryNote.innerText()).replace(/\s+/g, " ").trim(),
          "Not an ethnicity. These are shares of reference populations. From reginald.cram."
        );
        assert.equal(await ancestryNote.locator("strong").innerText(), "Not an ethnicity.");
        assert.equal(await ancestryInfo.getAttribute("aria-describedby"), await ancestryNote.getAttribute("id"));
        await page.keyboard.press("Escape");
        await ancestryNote.waitFor({ state: "hidden" });
      }),
      ...["light", "dark"].map((colorScheme) =>
        withPersonFixture(
          { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, colorScheme },
          async (page) => {
            const summary = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
            await page.addStyleTag({
              content: ".lineage-external-links .ui-button { font-size: calc(var(--fs-xs) * 1.25) !important; }",
            });
            for (const [hg, names] of [
              ["J-L26", ["YFull", "HRAS", "FTDNA"]],
              ["H1a+152", ["PhyloTree", "HRAS", "FTDNA"]],
            ]) {
              const group = summary.getByRole("group", { name: `External links for ${hg}`, exact: true }); // locator-guard: dynamic — fixture haplogroup label
              for (const name of names) {
                const chip = group.getByRole("button", { name, exact: true }); // locator-guard: dynamic — lineage service names
                await chip.waitFor();
                const box = await chip.boundingBox();
                assert.ok(box && box.height >= 44, `Expected mobile touch target >= 44px, got ${box?.height}`);
                const groupBox = await group.boundingBox();
                assert.ok(
                  groupBox && box.x >= groupBox.x && box.x + box.width <= groupBox.x + groupBox.width,
                  `${name} fits its column on mobile`
                );
                const mark = chip.locator(".service-mark");
                if ((await mark.count()) > 0) {
                  const markBox = await mark.boundingBox();
                  assert.ok(markBox && markBox.width === 16 && markBox.height === 16, "Service mark remains legible");
                  assert.ok(await mark.evaluate((image) => image.complete && image.naturalWidth > 0));
                }
                assert.ok(await chip.getAttribute("title"), `${name} retains its destination description`);
              }
            }
            await assertMainFits(page);
            await mkdir(output, { recursive: true });
            await page.screenshot({ path: `${output}/chips-390-${colorScheme}-wide.png`, fullPage: true });
          }
        )
      ),
      // Saved-only female person (stale index -> no runnable ySource): Maternal line still appears first.
      (async () => {
        const page = await browser.newPage({ viewport: { width: 1280, height: 860 }, colorScheme: "light" });
        const femaleId = "f".repeat(32);
        const staleFileId = "9".repeat(64);
        const stalePath = "/data/claire-stale.bam";
        try {
          await page.clock.install();
          await page.addInitScript(() => {
            globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
          });
          await page.route("**/v1/library*", (route) =>
            route.fulfill({
              json: {
                people: [
                  {
                    id: femaleId,
                    name: "Claire",
                    sex_evidence: { value: "Female", method: "chrX/chrY depth", confidence: "high", declared: false },
                    files: [
                      {
                        id: staleFileId,
                        location: stalePath,
                        name: "claire-stale.bam",
                        kind: "BAM",
                        size_bytes: 500_000_000,
                        status: "ready",
                        readiness: { index: "stale" },
                        build: "GRCh38",
                        sex_evidence: {
                          value: "Female",
                          method: "chrX/chrY depth",
                          confidence: "high",
                          declared: false,
                        },
                      },
                    ],
                  },
                ],
                unassigned: [],
              },
            })
          );
          await page.route("**/v1/jobs?source=*", (route) =>
            route.fulfill({
              json: {
                jobs: [
                  { id: "y-claire", op: "lineage/y", status: "succeeded" },
                  { id: "mt-claire", op: "lineage/mt", status: "succeeded" },
                ],
              },
            })
          );
          await page.route(/\/v1\/jobs\/(y-claire|mt-claire)$/, (route) => {
            const id = route.request().url().split("/").at(-1);
            const payload =
              id === "y-claire"
                ? { id, op: "lineage/y", status: "succeeded", result: { metrics: { haplogroup: "R1b" } } }
                : { id, op: "lineage/mt", status: "succeeded", result: { metrics: { haplogroup: "H1a+152" } } };
            return route.fulfill({ json: payload });
          });
          await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
          await gotoAndLoadSavedResults(page, `${url}/next/people/${slugFor(femaleId)}`, {
            ready: () => page.getByRole("heading", { name: "Claire", exact: true }).waitFor(), // locator-guard: dynamic — fixture person name
          });
          const summary = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
          await summary.getByText("H1a+152", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
          const headings = await summary
            .locator("dl.sheet.lineage dt strong")
            .evaluateAll((nodes) => nodes.map((node) => node.textContent?.trim()));
          assert.deepEqual(headings, ["Maternal line", "Paternal line"]);
        } finally {
          await page.close();
        }
      })(),
    ]);
  }
);
