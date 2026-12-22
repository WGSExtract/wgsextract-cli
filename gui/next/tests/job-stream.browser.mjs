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
