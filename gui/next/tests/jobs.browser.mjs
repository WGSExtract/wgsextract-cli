import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w2b/", import.meta.url));

async function openBrowser(t) {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light", locale: "en-US" });
  return { page, url };
}

test("#2009: the installed Library starts the CLI before the first passive Jobs snapshot", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });
  let listening = false;
  await page.route(`${url}/v1/library`, async (route) => {
    const response = await route.fetch();
    listening = true;
    await route.fulfill({ response });
  });
  await page.route(`${url}/api/next/jobs?detail=1`, (route) =>
    listening ? route.fulfill({ json: { jobs: [] } }) : route.fulfill({ status: 503 }));
  const snapshot = page.waitForResponse(`${url}/api/next/jobs?detail=1`);
  await page.goto(`${url}/next/`);
  assert.equal((await snapshot).status(), 200);
});

test("Jobs renders live mock progress, confirmation, reconnect and saved results", { timeout: 55_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const mutations = [];
  page.on("request", (request) => { if (request.method() !== "GET") mutations.push(request.url()); });

  await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.goto(`${url}/next/#jobs`);
  await page.getByRole("heading", { name: "No jobs yet" }).waitFor();
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/jobs-empty-light.png`, animations: "disabled" });
  await page.unroute("**/v1/jobs?detail=1");

  await page.route("**/v1/jobs?detail=1", async (route) => {
    const response = await route.fetch();
    const { jobs } = await response.json();
    await route.fulfill({ response, json: { jobs: [...jobs, {
      id: "fixture-download", op: "ref/library", lane: "download", kind: "job",
      status: "running", created: "2099-01-01",
      progress: { stage: "download", step: "download:reference.fa.gz", fraction: 0.5,
        fraction_scope: "step", bytes_done: 512, bytes_total: 1024, eta_s: 30 },
    }] } });
  });
  await verifyJobsWorkflow(page, url, mutations);
});

test("Jobs names known people and never infers queue position, timing or unreported steps", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const created = "2026-01-01";
  await page.route("**/v1/library", (route) => route.fulfill({ json: {
    people: [
      { id: "ada", name: "Ada", files: [{ id: "input", name: "example.bam", status: "ready" }] },
      { id: "other", name: "Output folder", files: [
        { id: "output", name: "aligned.bam", status: "ready", job: "running", source_ids: ["input"] },
      ] },
    ],
    unassigned: [],
  } }));
  await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [
    { id: "running", op: "realign", status: "running", created },
    { id: "queued", op: "bam/sort", status: "queued", created },
    { id: "transfer", op: "ref/library", lane: "download", status: "queued", created,
      queue: { position: 2, eta_s: 30, reason: "download_slot" } },
  ] } }));
  await page.route("**/v1/jobs/running/events", (route) => route.fulfill({
    contentType: "text/event-stream",
    body: [
      { step: "Extract reads", step_status: "succeeded" },
      { step: "Align reads", step_status: "running", fraction: 0.4, fraction_scope: "step" },
    ].map((data, i) => `id: ${i + 1}\nevent: progress\ndata: ${JSON.stringify(data)}\n\n`).join(""),
  }));
  await page.goto(`${url}/next/#jobs`);
  const running = page.getByRole("article", { name: "Realign genome for Ada" });
  const timeline = running.getByRole("list", { name: "Reported steps for Realign genome for Ada" });
  await timeline.getByText("Extract reads").waitFor();
  await timeline.getByText("Align reads").waitFor();
  assert.equal(await timeline.getByRole("listitem").count(), 2);
  const queued = page.getByRole("region", { name: "Queued", exact: true });
  await queued.getByText("Queue position unknown", { exact: false }).waitFor();
  await queued.getByText("Start time unknown", { exact: false }).waitFor();
  const downloads = page.getByRole("region", { name: "Downloads", exact: true });
  await downloads.getByText("Waiting for a download slot.").waitFor();
  await downloads.getByText("Queue position 2 · Starts in about 30 sec").waitFor();
});

test("Alternate output rejects failed preflight and reuses the same ID after an uncertain submission", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const original = {
    id: "original", op: "bam/sort", status: "failed", created: "2026-01-01", output_count: 0,
    error: { code: "estimated_disk_shortfall", message: "Not enough space." },
  };
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential"; });
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [original] } }));
  await page.route("**/api/next/jobs/original?full=1", (route) => route.fulfill({ json: {
    ...original, params: { input: "/fixtures/example.bam", outdir: "/fixtures/full", network: "full", allow_large_download: true },
  } }));
  const properties = Object.fromEntries(["input", "outdir", "network"].map((key) => [key, { type: "string" }]));
  const ids = [];
  await page.route("**/v1/ops/bam/sort", async (route) => {
    const request = route.request();
    if (request.method() === "GET") return route.fulfill({ json: { kind: "job", params: { properties } } });
    const id = request.headers()["x-wgse-job-id"];
    ids.push(id);
    if (ids.length === 1) return route.abort();
    assert.deepEqual(request.postDataJSON(), { input: "/fixtures/example.bam", outdir: "/fixtures/alternate", network: "off" });
    return route.fulfill({ status: 202, json: { id } });
  });
  await page.route("**/v1/jobs/*", (route) => route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } }));
  await page.route("**/v1/estimate", (route) => {
    const rejected = route.request().postDataJSON().params.outdir === "/fixtures/still-full";
    return route.fulfill({ json: {
      ready: true, diagnostics: rejected ? [{ code: "estimated_disk_shortfall", message: "The alternate disk is also full." }] : [],
    } });
  });
  await page.goto(`${url}/next/#jobs`);
  await page.getByRole("button", { name: "Choose another output folder" }).click();
  const recovery = page.getByRole("form", { name: "Choose another output folder" });
  const field = recovery.getByLabel("Output folder");
  await field.fill("/fixtures/still-full");
  await recovery.getByRole("button", { name: "Check folder" }).click();
  await recovery.getByText("The alternate disk is also full.").waitFor();
  assert.equal(await recovery.getByRole("button", { name: "Start offline in this folder" }).count(), 0);
  await field.fill("/fixtures/alternate");
  await recovery.getByRole("button", { name: "Check folder" }).click();
  await recovery.getByRole("button", { name: "Start offline in this folder" }).click();
  await recovery.getByRole("button", { name: "Resend with the same job ID" }).click();
  const result = await recovery.getByRole("link", { name: "View new job" }).getAttribute("href");
  assert.equal(ids.length, 2);
  assert.ok(ids[0] && ids[0] !== original.id);
  assert.equal(ids[0], ids[1]);
  assert.equal(result, `#jobs/${ids[0]}`);
});

async function verifyJobsWorkflow(page, url, mutations) {
  const downloads = page.getByRole("region", { name: "Downloads", exact: true });
  await downloads.getByText("512 byte of 1 kB transferred", { exact: false }).waitFor();
  await downloads.getByRole("button", { name: "Stop job…" }).click();
  await page.getByRole("dialog").getByText(/partial download can be reused/).waitFor();
  await page.keyboard.press("Escape");

  const running = page.getByRole("region", { name: "Running", exact: true });
  const progress = running.getByRole("progressbar");
  await progress.waitFor();
  const initial = Number(await progress.getAttribute("value"));
  await page.waitForFunction((previous) => Number(document.querySelector(".job-progress progress")?.value) > previous, initial);
  await page.getByRole("navigation").getByRole("link", { name: /Jobs.*active/ }).waitFor();
  await running.getByRole("button", { name: "Stop job…" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Keep job" }).waitFor();
  assert.equal(await dialog.getByRole("button", { name: "Keep job" }).evaluate((button) => button === document.activeElement), true);
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await page.screenshot({ path: `${output}/jobs-light.png`, animations: "disabled" });

  await page.route("**/v1/jobs?detail=1", (route) => route.abort(), { times: 1 });
  await page.getByText("Lost the connection to the server").waitFor();
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByText("Lost the connection to the server").waitFor({ state: "hidden" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await page.screenshot({ path: `${output}/jobs-dark.png`, animations: "disabled" });

  await page.getByRole("region", { name: "History" }).getByRole("link", { name: "View result" }).first().click();
  await page.getByRole("heading", { name: "Files made" }).waitFor();
  await page.screenshot({ path: `${output}/result-dark.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("light");
  await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
  await page.screenshot({ path: `${output}/result-light.png`, animations: "disabled" });
  assert.deepEqual(mutations, []);
  assert.equal((await fetch(`${url}/v1/jobs/missing`, { method: "DELETE" })).status, 404);
}
