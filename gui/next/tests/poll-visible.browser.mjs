import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2785: App disk polling refreshes immediately when the window becomes visible", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.testHidden = true;
    Object.defineProperty(document, "hidden", { get: () => globalThis.testHidden });
  });
  let reads = 0;
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { version: "empty", people: [], unassigned: [], unlisted: [], truncated: false } })
  );
  await page.route("**/v1/disks", (route) => {
    reads += 1;
    return route.fulfill({ json: { disks: [] } });
  });
  await page.goto(`${url}/next/`);
  await page.locator("#app[data-state='ready']").waitFor();
  await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
  const initialReads = reads;
  await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 1_000));
  await page.clock.fastForward(10_000);
  assert.equal(reads, initialReads);
  const refreshed = page.waitForResponse("**/v1/disks", { timeout: 5_000 });
  await page.evaluate(() => {
    globalThis.testHidden = false;
    document.dispatchEvent(new globalThis.Event("visibilitychange"));
  });
  await refreshed;
  assert.equal(reads, initialReads + 1);
  await page.evaluate(() => {
    globalThis.testHidden = true;
    document.dispatchEvent(new globalThis.Event("visibilitychange"));
  });
  await page.clock.fastForward(10_000);
  assert.equal(reads, initialReads + 1);
});

async function pendingLibrary(t, { holdRefresh = false, assignment = false } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.testHidden = false;
    Object.defineProperty(document, "hidden", { get: () => globalThis.testHidden });
  });
  let disks = 0;
  let libraries = 0;
  const held = Promise.withResolvers();
  t.after(() => held.resolve());
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/library*", async (route) => {
    libraries += 1;
    if (holdRefresh && libraries === 2) await held.promise;
    await route.fulfill({
      json: {
        version: assignment && libraries >= 2 ? "user-refresh-version" : "pending",
        people: [],
        unassigned: [
          {
            id: "a".repeat(64),
            name: "pending.bam",
            tag: "BAM",
            status: "ready",
            size_gb: 1,
            sex_pending: true,
            ...(assignment
              ? { selection: { root: "fixture", path: "pending.bam", file_version: "pending-file-version" } }
              : {}),
          },
        ],
        unlisted: [],
        truncated: false,
      },
    });
  });
  await page.route("**/v1/disks", (route) => {
    disks += 1;
    return route.fulfill({ json: { disks: [] } });
  });
  await page.goto(assignment ? `${url}/next/add/file/${slugFor("a".repeat(64))}` : `${url}/next/`);
  await page.getByText("pending.bam", { exact: true }).first().waitFor(); // locator-guard: dynamic — fixture filename
  await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 100));
  const visibility = (hidden) =>
    page.evaluate((value) => {
      globalThis.testHidden = value;
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
    }, hidden);
  return { page, visibility, held, disks: () => disks, libraries: () => libraries };
}

test("#2785: pending metadata and disk refresh coalesce on visibility return", async (t) => {
  const flow = await pendingLibrary(t);
  await flow.visibility(true);
  const before = flow.disks();
  const library = flow.page.waitForResponse("**/v1/library*");
  const disk = flow.page.waitForResponse("**/v1/disks");
  await flow.visibility(false);
  await (await library).finished();
  await (await disk).finished();
  await flow.page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
  assert.equal(flow.disks(), before + 1);
});

test("#2785: metadata refresh retains visibility return during an outstanding read", async (t) => {
  const flow = await pendingLibrary(t, { holdRefresh: true });
  await flow.visibility(true);
  const second = flow.page.waitForRequest("**/v1/library*");
  await flow.visibility(false);
  await second;
  await flow.visibility(true);
  await flow.visibility(false);
  const resumed = flow.page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/v1/library" && flow.libraries() >= 3,
    { timeout: 5_000 }
  );
  flow.held.resolve();
  await resumed;
  assert.equal(flow.libraries(), 3);
});

test("#2785: JobResult retains visibility return during an outstanding read", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.testHidden = false;
    Object.defineProperty(document, "hidden", { get: () => globalThis.testHidden });
  });
  const held = Promise.withResolvers();
  t.after(() => held.resolve());
  let reads = 0;
  const job = {
    id: "visibility-job",
    op: "qc/coverage",
    kind: "job",
    status: "running",
    created: "2026-12-16T00:00:00Z",
  };
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [job], complete: true } }));
  await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
  await page.route("**/api/next/jobs/visibility-job?connect=1", async (route) => {
    reads += 1;
    if (reads === 2) await held.promise;
    await route.fulfill({ json: { ...job, status: reads >= 3 ? "succeeded" : "running" } });
  });
  await page.route("**/api/next/jobs/visibility-job/outputs", (route) => route.fulfill({ json: { files: [] } }));
  await page.route("**/api/next/jobs/visibility-job/provenance", (route) =>
    route.fulfill({ json: { provenance: null } })
  );
  const initial = page.waitForResponse("**/api/next/jobs/visibility-job?connect=1");
  await page.goto(`${url}/next/jobs/visibility-job`);
  await (await initial).finished();
  await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 100));
  const visibility = (hidden) =>
    page.evaluate((value) => {
      globalThis.testHidden = value;
      document.dispatchEvent(new globalThis.Event("visibilitychange"));
    }, hidden);
  await visibility(true);
  const second = page.waitForRequest("**/api/next/jobs/visibility-job?connect=1");
  await visibility(false);
  await second;
  await visibility(true);
  await visibility(false);
  const third = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/next/jobs/visibility-job" && reads >= 3,
    { timeout: 5_000 }
  );
  held.resolve();
  await third;
  assert.equal(reads, 3);
});

test("#2785: metadata polling preserves a deferred explicit Add library refresh and its version", async (t) => {
  const flow = await pendingLibrary(t, { holdRefresh: true, assignment: true });
  const refreshFailed = flow.page.getByRole("alert").filter({ hasText: "Couldn’t refresh the library." });
  const versions = [];
  await flow.page.route("**/v1/library/register", (route) => {
    versions.push(route.request().postDataJSON().version);
    return route.fulfill({ status: 409, json: { error: { code: "library_changed" } } });
  });
  await flow.page.getByLabel("Name of the new person").fill("Polling test person");
  const add = flow.page.getByRole("button", { name: "Add file", exact: true });
  await add.click();
  const refresh = flow.page.getByRole("button", { name: "Refresh library", exact: true });
  await refresh.waitFor();
  const userRead = flow.page.waitForRequest("**/v1/library*");
  await refresh.click();
  await userRead;
  await flow.visibility(true);
  await flow.visibility(false);
  await flow.page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
  const userResponse = flow.page.waitForResponse("**/v1/library*");
  flow.held.resolve();
  await (await userResponse).finished();
  await refresh
    .and(flow.page.locator(":enabled"))
    .or(add.and(flow.page.locator(":enabled")))
    .first()
    .waitFor();
  assert.equal(await refreshFailed.count(), 0);
  assert.equal(flow.libraries(), 2, "metadata refresh should share the outstanding user read");
  await add.click();
  await refresh.waitFor();
  assert.deepEqual(versions, ["pending", "user-refresh-version"]);
});
