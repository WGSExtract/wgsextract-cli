import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w2b-states/", import.meta.url));

test("States shows loading, the latest saved outcomes, and a stale snapshot without inventing examples", { timeout: 55_000 }, async (t) => {
  const url = await startPreview(t);
  const system = "/usr/bin/chromium";
  const browser = await chromium.launch({
    executablePath: !existsSync(chromium.executablePath()) && existsSync(system) ? system : undefined,
  });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light", locale: "en-US" });
  const saved = {
    id: "saved-fixture", op: "ref/count-ns", status: "succeeded",
    result: { outputs: [{ path: "counts.csv" }, { path: "counts.bin" }], warnings: [{ code: "fixture-warning" }] },
    created: "2026-12-03T08:13:00Z", finished: "2026-12-03T08:19:00Z",
  };
  const jobs = [
    saved,
    { id: "fixture-active", op: "bam/index", status: "running", created: "2026-12-03T08:22:00Z" },
    { id: "fixture-problem", op: "ref/library", status: "failed", created: "2026-12-03T08:23:00Z",
      error: { code: "missing_dependency", message: "An indexing tool is missing." } },
    { id: "fixture-stopped", op: "ref/index", status: "cancelled", created: "2026-12-03T08:25:00Z",
      error: { message: "Cancelled before it started." } },
  ];
  const listing = Promise.withResolvers();
  t.after(() => listing.resolve());
  let mode = "empty";
  await page.route("**/v1/jobs?detail=1", async (route) => {
    await listing.promise;
    if (mode === "stale") await route.abort();
    else await route.fulfill({ json: { jobs: mode === "empty" ? [] : jobs } });
  });

  await page.goto(`${url}/next/#jobs`);
  await page.getByRole("link", { name: "Review states" }).click();
  await page.getByRole("heading", { name: "Empty, loading and error states" }).waitFor();
  await page.getByText("Loading jobs…", { exact: true }).waitFor();
  listing.resolve();
  await page.getByRole("heading", { name: "No jobs yet" }).waitFor();
  await page.getByText("Connected to the demo fixture", { exact: true }).waitFor();
  assert.equal(await page.getByRole("region", { name: "Problems" }).count(), 0);

  mode = "saved";
  await page.getByRole("button", { name: "Refresh states" }).click();
  await page.getByText("2 outputs · 1 warning", { exact: true }).waitFor();
  await page.getByRole("region", { name: "Problems", exact: true }).getByText("missing_dependency", { exact: true }).waitFor();
  assert.equal(await page.getByRole("link", { name: "Review analysis tools" }).getAttribute("href"), "#install");
  await page.getByRole("region", { name: "Results", exact: true }).getByText("Cancelled before it started.").waitFor();
  await page.getByRole("region", { name: "In progress", exact: true }).getByText("No matching job was reported.", { exact: true }).waitFor();
  await page.getByRole("heading", { name: "Not recorded in Jobs" }).waitFor();
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/states-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/states-dark.png`, animations: "disabled" });
  await page.setViewportSize({ width: 390, height: 844 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);

  mode = "stale";
  await page.getByRole("button", { name: "Refresh states" }).click();
  await page.getByText("Lost the connection to the server", { exact: true }).waitFor();
  await page.getByText(/Last update:/).waitFor();
  await page.getByText("2 outputs · 1 warning", { exact: true }).waitFor();
  mode = "saved";
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByText("Connected to the demo fixture", { exact: true }).waitFor();

  const event = Promise.withResolvers();
  t.after(() => event.resolve());
  await page.route("**/v1/jobs/fixture-active/events", async (route) => {
    await event.promise;
    await route.fulfill({ contentType: "text/event-stream", body: 'event: status\ndata: {"status":"succeeded"}\n\n' });
  });
  await page.getByRole("link", { name: "Open Jobs to see Index alignment" }).click();
  await page.getByRole("region", { name: "Running", exact: true }).getByText("Index alignment", { exact: true }).waitFor();
  mode = "stale";
  event.resolve();
  await page.getByText("Lost the connection to the server", { exact: true }).waitFor();
  await page.getByRole("link", { name: "Review states" }).click();
  await page.getByRole("region", { name: "In progress", exact: true }).getByText("Index alignment", { exact: true }).waitFor();
  await page.getByText("Checking the connection…", { exact: true }).waitFor({ state: "hidden" });

  mode = "saved";
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByText("Connected to the demo fixture", { exact: true }).waitFor();
  await page.route(`**/v1/jobs/${saved.id}`, (route) => route.fulfill({ json: { ...saved, result: undefined } }));
  await page.getByRole("link", { name: "View result for ref/count-ns" }).click();
  await page.getByText("No result manifest was recorded for this job.").waitFor();
});
