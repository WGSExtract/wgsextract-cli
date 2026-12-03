import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/next-home/", import.meta.url));

test("#1998: tool preflight does not start a job and blocks Start until a successful check", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t, ["--mock-tool-jobs"]);
  const description = await fetch(`${url}/v1/ops/realign`);
  assert.equal(description.status, 200);
  assert.ok((await description.json()).params.required.includes("input"));
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const submissions = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/v1/ops/realign")) {
      submissions.push(request.headers()["x-wgse-job-id"]);
    }
  });
  await page.route("**/v1/estimate", (route) => route.fulfill({ json: {
    ready: false,
    diagnostics: [{ code: "missing_reference", field: "ref", severity: "error", message: "Reference unavailable." }],
    steps: [], output_bytes: null, temp_bytes: null, memory_bytes: null, download_bytes: null,
    uncertainty: [],
  } }), { times: 1 });
  await page.goto(`${url}/next/#tools`);
  const catalog = page.getByRole("navigation", { name: "Tool catalog" });
  await catalog.getByRole("link", { name: "Sort & index" }).waitFor();
  await page.getByLabel("Find a tool").fill("bwa");
  assert.equal(await catalog.getByRole("link", { name: "Sort & index" }).count(), 0);
  await page.getByLabel("Find a tool").clear();
  const toolOutput = fileURLToPath(new URL("../../../out/w3/", import.meta.url));
  await mkdir(toolOutput, { recursive: true });
  const input = page.getByRole("textbox", { name: /^Input(?: file)?$/i });
  try { await input.fill("/example/reads.bam", { timeout: 6000 }); }
  catch (error) {
    throw new Error(await page.locator("article").ariaSnapshot(), { cause: error });
  }
  await page.getByRole("button", { name: "Check inputs" }).click();
  await page.getByText("Reference unavailable.").waitFor();
  assert.equal(await page.getByRole("button", { name: "Start" }).isDisabled(), true);
  assert.equal(submissions.length, 0);
  await page.getByRole("button", { name: "Check again" }).click();
  await page.getByText(/Preflight checks passed/).waitFor();
  await page.getByText(/GPU: Metal/).waitFor();
  await page.evaluate(() => globalThis.scrollTo(0, 0));
  await page.screenshot({ path: `${toolOutput}/tool-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await page.screenshot({ path: `${toolOutput}/tool-dark.png`, animations: "disabled" });

  await page.route("**/v1/ops/realign", async (route) => {
    assert.ok((await route.fetch()).ok());
    await route.abort();
  }, { times: 1 });
  await page.getByRole("button", { name: "Start" }).click();
  await page.getByRole("link", { name: "View job" }).click();
  await page.getByRole("heading", { name: "Job status" }).waitFor();
  await page.getByRole("status").getByText("realign").waitFor();
  assert.equal(submissions.length, 1);
  assert.match(submissions[0], /^[a-f0-9-]{36}$/);
  assert.ok(page.url().endsWith(`/next/#jobs/${submissions[0]}`));
  const duplicate = await fetch(`${url}/v1/ops/realign`, {
    method: "POST",
    headers: { "content-type": "application/json", "x-wgse-job-id": submissions[0] },
    body: "{}",
  });
  assert.equal(duplicate.status, 409);
});

test("Home shows the v2 library, updates measured progress, and renders both themes", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  await page.route("**/v1/library", (route) => route.abort(), { times: 1 });
  await page.goto(`${url}/next/`);
  await page.getByRole("alert").waitFor();
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByRole("table").getByText("Not assigned").waitFor();
  assert.match(await page.locator("main").textContent(), /GRCh38 · hs38/);

  const progress = page.getByRole("progressbar");
  await page.locator("progress[value]").waitFor();
  const initial = Number(await progress.getAttribute("value"));
  await page.waitForFunction((previous) => Number(document.querySelector("progress")?.value) > previous, initial);

  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/home-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await page.screenshot({ path: `${output}/home-dark.png`, animations: "disabled" });

  const person = page.getByRole("navigation").getByRole("link", { name: /gordon/i });
  await person.focus();
  await page.keyboard.press("Enter");
  await page.getByRole("heading", { name: /gordon/i }).waitFor();
  assert.equal(await page.getByRole("table").getByText("Not assigned").count(), 0);
  assert.deepEqual(outbound, []);
  assert.equal((await fetch(`${url}/v1/mock/state`)).status, 404);
  assert.equal((await fetch(`${url}/v1/library`, { method: "POST" })).status, 404);
});
