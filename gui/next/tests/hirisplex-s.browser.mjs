import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const title = "Eye, hair and skin colour (HIrisPlex-S)";
const op = "report/hirisplex-s";

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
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
    for (let leadMs = 10; ; leadMs = Math.min(leadMs * 2, 50)) {
      const now = await page.evaluate(() => Date.now());
      try {
        startTime = now + leadMs;
        await page.clock.pauseAt(startTime);
        paused = true;
        break;
      } catch (error) {
        if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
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

test(
  "HIrisPlex-S on a person has one local export action and reloads saved coverage",
  { timeout: 45_000 },
  async (t) => {
    const [url, browser] = await runConcurrent([startPreview(t, ["--mock-guided"]), launchBrowser(t)]);
    const page = await browser.newPage({ viewport: { width: 390, height: 900 } });
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    t.after(() => assert.deepEqual(pageErrors, [], "HIrisPlex-S must not raise browser errors"));
    await page.clock.install();
    const outbound = [];
    const external = [];
    await page.route(
      (target) => target.origin !== url,
      (route) => {
        outbound.push(route.request().url());
        return route.abort();
      }
    );
    await page.route(`${url}/api/docs/open`, (route) => {
      external.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });

    const source = "/data/fixture.gvcf.gz";
    const id = randomUUID();
    const created = "2026-01-01T00:00:00Z";
    const summary = { id, op, created, finished: created, status: "succeeded", inputs: { paths: [source] } };
    const file = { id: "trait-input", tag: "gVCF", name: "fixture.gvcf.gz", path: source, status: "ready", size_gb: 1 };
    const person = { id: "traits-fixture", name: "Avery", files: [file] };
    const library = await (await fetch(`${url}/v1/library`)).json();
    await page.route(`${url}/v1/library`, (route) =>
      route.fulfill({ json: { ...library, people: [person], files: [file] } })
    );
    let saved = false;
    await page.route(
      (target) => target.pathname === "/v1/jobs" && target.searchParams.has("source"),
      (route) =>
        route.fulfill({
          json: {
            jobs: saved && new URL(route.request().url()).searchParams.get("source") === source ? [summary] : [],
          },
        })
    );
    await page.route(`${url}/v1/jobs/${id}`, (route) =>
      route.fulfill({
        json: {
          ...summary,
          result: {
            metrics: { called_markers: 39, total_markers: 41 },
            details: { missing_markers: ["rs12203592"], low_coverage_markers: ["rs12913832"] },
            outputs: [{ path: "/data/exports/fixture_hirisplex-s.csv", role: "hirisplex_s_csv" }],
          },
        },
      })
    );
    let perJobStreams = 0;
    await page.route(`${url}/v1/jobs/*/events`, (route) => {
      perJobStreams += 1;
      return route.abort();
    });
    await page.route(`${url}/v1/jobs?detail=1`, (route) =>
      route.fulfill({ json: { jobs: saved ? [summary] : [], complete: true } })
    );

    const estimates = [];
    await page.route(`${url}/v1/estimate`, (route) => {
      const body = route.request().postDataJSON();
      if (body.op !== op) return route.continue();
      estimates.push(body.params);
      return route.fulfill({ json: { ready: true, diagnostics: [] } });
    });
    // Keep the fixture asynchronous even if the request arrives before click() returns.
    const submissionGate = Promise.withResolvers();
    t.after(() => submissionGate.resolve());
    const submissions = [];
    await page.route(`${url}/v1/ops/${op}`, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      await submissionGate.promise;
      submissions.push(route.request().postDataJSON());
      saved = true;
      return route.fulfill({ status: 202, json: { id, op, status: "running", created } });
    });

    await page.goto(`${url}/next/people/${slugFor(person.id)}`);
    await page.getByRole("link", { name: `More tasks for ${person.name}`, exact: true }).click();
    const main = page.getByRole("main");
    await main.getByRole("heading", { name: `Tasks for ${person.name}`, exact: true }).waitFor();
    const create = main.getByRole("button", { name: "Create CSV", exact: true });
    await triggerDebouncedEstimate(page, url, () => main.getByRole("link", { name: title }).click(), {
      waitForReady: async () => {
        await page.getByRole("heading", { name: title, exact: true }).waitFor();
        await create.waitFor();
      },
    });
    const sourceCard = page.getByRole("region", { name: "Source file", exact: true });
    await sourceCard.getByText(file.name, { exact: true }).waitFor(); // locator-guard: dynamic — mock fixture filename
    await sourceCard.getByText(/MIN_DP/).waitFor();
    await page.getByText(/upload the CSV yourself/).waitFor();
    await page.getByText(/predictions, not diagnoses/).waitFor();
    const options = main.getByText("All options", { exact: true });
    await create.click({ trial: true });
    assert.deepEqual(estimates.at(-1), { input: source, network: "off" });
    await assertMainFits(page);
    await options.click();
    assert.equal(await main.getByRole("region", { name: "Source file", exact: true }).count(), 1);
    assert.equal(await create.count(), 1);
    await main.getByRole("textbox", { name: "Output folder" }).fill("/data/exports");
    await main.getByRole("combobox", { name: "Genome Build" }).selectOption({ label: "T2T CHM13 v2.0" });
    const minReads = main.getByRole("spinbutton", { name: "Minimum reads per marker" });
    await triggerDebouncedEstimate(page, url, () => minReads.fill("12"));
    assert.equal(await main.getByRole("textbox", { name: "Reference FASTA" }).count(), 0);
    await assertMainFits(page);
    await options.click();
    await minReads.waitFor({ state: "hidden" });
    const submitted = page.waitForResponse(
      (response) => response.url() === `${url}/v1/ops/${op}` && response.request().method() === "POST"
    );
    void submitted.catch(() => undefined);
    await create.click();
    submissionGate.resolve();
    await (await submitted).finished();

    const payload = { input: source, network: "off", outdir: "/data/exports", build: "CHM13v2.0", min_dp: 12 };
    assert.deepEqual(submissions, [payload]);
    assert.deepEqual(estimates.at(-1), payload);
    const result = main.getByRole("region", { name: "Saved HIrisPlex-S export" });
    await result.getByText("Called: 39 of 41", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("Missing or unusable: 1", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("Low coverage: 1", { exact: true }).waitFor(); // locator-guard: dynamic — measured fixture coverage
    await result.getByText("rs12203592", { exact: true }).waitFor(); // locator-guard: dynamic — marker from result
    await result.getByText("rs12913832", { exact: true }).waitFor(); // locator-guard: dynamic — marker from result
    await page.reload();
    await result.getByRole("link", { name: "View saved result" }).waitFor();
    await result.getByText("fixture_hirisplex-s.csv", { exact: true }).waitFor(); // locator-guard: dynamic — generated filename
    assert.equal(perJobStreams, 0, "HIrisPlex-S must subscribe to the shared jobs store");
    assert.deepEqual(external, []);
    assert.deepEqual(outbound, []);

    // Preview has no desktop credential; add one only to exercise the installed click handler.
    await page.evaluate(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-loopback-token";
    });
    const opened = page.waitForResponse(`${url}/api/docs/open`);
    void opened.catch(() => undefined);
    await page.getByRole("button", { name: "Open Erasmus MC calculator" }).click();
    await opened;
    assert.deepEqual(external, [{ url: "https://hirisplex.erasmusmc.nl/" }]);
    assert.deepEqual(outbound, []);
  }
);

test("HIrisPlex-S retries the original submission only after unknown_job", { timeout: 90_000 }, async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t, ["--mock-guided"]), launchBrowser(t)]);
  const page = await browser.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  t.after(() => assert.deepEqual(pageErrors, [], "HIrisPlex-S must not raise browser errors"));
  page.setDefaultTimeout(25_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  await page.clock.install();
  await page.route(`${url}/v1/estimate`, (route) => route.fulfill({ json: { ready: true, diagnostics: [] } }));
  const attempts = [];
  await page.route(`${url}/v1/ops/${op}`, (route) => {
    const request = route.request();
    if (request.method() === "GET")
      return route.fulfill({
        json: {
          kind: "job",
          summary: "Fixture operation",
          certification: "Tested",
          command: "fixture",
          op,
          params: {
            properties: { input: { type: "string" }, outdir: { type: "string" }, network: { type: "string" } },
            required: ["input"],
          },
        },
      });
    const id = request.headers()["x-wgse-job-id"];
    attempts.push({ id, params: request.postDataJSON() });
    if (attempts.length === 1) return route.abort();
    // The server recorded the retry, but the client still did not get a receipt.
    return route.fulfill({ status: 409, json: { error: { code: "job_id_in_use" } } });
  });
  const lookups = [];
  await page.route(
    (target) => target.origin === url && /^\/v1\/jobs\/(?!events$)[^/]+$/.test(target.pathname),
    (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      lookups.push(id);
      if (lookups.length === 1) return route.fulfill({ status: 404, json: { error: { code: "not_found" } } });
      if (lookups.length === 2) return route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } });
      return route.fulfill({ json: { id, op, status: "running" } });
    }
  );
  let releaseEvents;
  const holdEvents = new Promise((resolve) => {
    releaseEvents = resolve;
  });
  t.after(() => releaseEvents());
  await page.route(`${url}/v1/jobs/*/events`, async (route) => {
    await holdEvents;
    await route
      .fulfill({ contentType: "text/event-stream", body: 'event: status\ndata: {"status":"running"}\n\n' })
      .catch(() => {});
  });

  await page.goto(`${url}/next/task/hirisplex-s`);
  const input = page.getByRole("textbox", { name: "Input file", exact: true });
  const outdir = page.getByRole("textbox", { name: "Output folder" });
  const create = page.getByRole("button", { name: "Create CSV", exact: true });
  const check = page.getByRole("button", { name: "Check submission" });
  const retry = page.getByRole("button", { name: "Retry this submission" });
  const source = "/data/traits.gvcf.gz";
  await input.fill(source);
  await page.getByText("All options", { exact: true }).click();
  await triggerDebouncedEstimate(page, url, () => outdir.fill("/data/original"));
  await create.click();
  await check.waitFor();
  assert.equal(await create.isDisabled(), true);
  assert.equal(await retry.count(), 0);

  await check.click();
  await page.getByRole("alert").filter({ hasText: "Couldn’t refresh the job status." }).waitFor();
  assert.equal(await retry.count(), 0);
  assert.equal(attempts.length, 1);

  // The form can change for another source, but the retry still uses the original settings.
  await input.fill("/data/other.vcf");
  await outdir.fill("/data/other-output");
  await input.fill(source);
  await check.click();
  await retry.click();
  await check.click();
  const view = page.getByRole("link", { name: "View job" });
  await view.waitFor();

  const id = attempts[0].id;
  assert.match(id, /^[a-f0-9-]{36}$/);
  assert.equal(await view.getAttribute("href"), `/next/jobs/${id.slice(0, 8)}`);
  assert.deepEqual(lookups, [id, id, id]);
  assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  assert.deepEqual(attempts[0].params, { input: source, outdir: "/data/original", network: "off" });
});
