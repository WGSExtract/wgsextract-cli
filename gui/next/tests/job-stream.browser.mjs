import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2785: Library tracks simultaneous jobs through one global stream", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    const originalFetch = globalThis.fetch;
    globalThis.fetch = (input, init) => {
      const path = new globalThis.URL(String(input), globalThis.location.origin).pathname;
      if (path === "/api/next/jobs/events") {
        globalThis.globalJobStreams = (globalThis.globalJobStreams ?? 0) + 1;
        const body = new globalThis.ReadableStream({
          start(controller) {
            globalThis.jobEvents = controller;
            init?.signal?.addEventListener("abort", () => controller.close(), { once: true });
          },
        });
        return Promise.resolve(new globalThis.Response(body, { headers: { "content-type": "text/event-stream" } }));
      }
      return originalFetch(input, init);
    };
  });
  const jobs = ["first", "second"].map((id) => ({
    id,
    op: "reads/align",
    status: "running",
    created: "2026-01-01T00:00:00Z",
  }));
  let finished = false;
  let perJobStreams = 0;
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { complete: true, jobs } }));
  await page.route(/\/(?:v1|api\/next)\/jobs\/[^/]+\/events$/, (route) => {
    perJobStreams += 1;
    return route.abort();
  });
  await page.route("**/v1/library*", (route) => {
    return route.fulfill({
      json: {
        version: finished ? "finished" : "running",
        people: [],
        unassigned: jobs.map(({ id }) => ({
          id: id.repeat(16),
          name: `${id}.bam`,
          kind: "BAM",
          size_bytes: 1000,
          readiness: { coordinate_sorted: true, index: "present" },
          status: finished ? "ready" : "being_made",
          ...(finished ? {} : { job: id }),
        })),
        unlisted: [],
      },
    });
  });
  await page.goto(`${url}/next/`);
  await page.locator("#app[data-state='ready']").waitFor();
  await page.getByText("first.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  await page.getByText("second.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  const rows = jobs.map(({ id }) =>
    page.locator(".file-row").filter({ has: page.getByText(`${id}.bam`, { exact: true }) })
  ); // locator-guard: dynamic — fixture filename
  for (const row of rows) await row.getByText("Being made", { exact: true }).waitFor();
  await page.waitForFunction(() => globalThis.jobEvents);
  finished = true;
  for (const job of jobs) job.status = "succeeded";
  await page.evaluate(() => {
    for (const id of ["first", "second"]) {
      globalThis.jobEvents.enqueue(
        new globalThis.TextEncoder().encode(
          `event: status\ndata: ${JSON.stringify({ job_id: id, status: "succeeded" })}\n\n`
        )
      );
    }
  });
  for (const row of rows) {
    await row.getByText("Ready", { exact: true }).waitFor();
    assert.equal(await row.getByText("Being made", { exact: true }).count(), 0);
  }
  assert.equal(await page.evaluate(() => globalThis.globalJobStreams), 1);
  assert.equal(perJobStreams, 0, "Library must not open additional per-job streams");
});

test("#2785: a stream lost while hidden reopens once on return and clears jobs removed meanwhile", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    globalThis.testHidden = false;
    globalThis.jobStreams = [];
    Object.defineProperty(document, "hidden", { get: () => globalThis.testHidden });
    const originalFetch = globalThis.fetch;
    globalThis.fetch = (input, init) => {
      const path = new globalThis.URL(String(input), globalThis.location.origin).pathname;
      if (path !== "/api/next/jobs/events") return originalFetch(input, init);
      const body = new globalThis.ReadableStream({
        start: (controller) => void globalThis.jobStreams.push(controller),
      });
      return Promise.resolve(new globalThis.Response(body, { headers: { "content-type": "text/event-stream" } }));
    };
  });
  const setHidden = (hidden) =>
    page.evaluate((value) => {
      globalThis.testHidden = value;
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
    }, hidden);
  const streams = () => page.evaluate(() => globalThis.jobStreams.length);
  const job = (id, name) => ({
    id,
    op: "reads/align",
    status: "succeeded",
    created: "2026-01-01T00:00:00Z",
    finished: "2026-01-01T01:00:00Z",
    params: { input: `/data/${name}.bam` },
    origin: { people: [name] },
  });
  let jobs = [job("kept", "Ada"), job("removed", "Grace")];
  let lists = 0;
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { version: "empty", people: [], unassigned: [], unlisted: [], truncated: false } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => {
    lists += 1;
    return route.fulfill({ json: { complete: true, jobs } });
  });
  await page.goto(`${url}/next/jobs`);
  const history = page.getByRole("region", { name: "History" });
  await page.waitForFunction(() => globalThis.jobStreams.length === 1);
  assert.equal(await history.getByRole("listitem").count(), 2);

  await setHidden(true);
  await page.evaluate(() => globalThis.jobStreams[0].error(new Error("connection lost")));
  const hiddenLists = lists;
  await page.clock.fastForward(120_000);
  assert.equal(await streams(), 1, "a hidden window must not reconnect");
  assert.equal(lists, hiddenLists, "a hidden window must not poll the job list");

  jobs = jobs.slice(0, 1);
  await setHidden(false);
  await page.clock.fastForward(1_000);
  await page.waitForFunction(() => globalThis.jobStreams.length === 2);
  await history.getByRole("listitem").nth(1).waitFor({ state: "detached" });
  assert.equal(await history.getByRole("listitem").count(), 1);

  const settledLists = lists;
  await page.clock.fastForward(20_000);
  assert.equal(await streams(), 2, "returning must open one stream");
  assert.equal(lists, settledLists, "a healthy stream replaces the list poll");
});
