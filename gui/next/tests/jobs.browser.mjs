import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w2b/", import.meta.url));

async function openPage(t) {
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  return browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
}

test("#2009: the installed Library starts the CLI before the first passive Jobs snapshot", { timeout: 30_000 }, async (t) => {
  const url = await startPreview(t);
  const page = await openPage(t);
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "test-shell"; });
  let listening = false;
  const library = `${url}/v1/library`;
  await page.route(`${library}?include_unlisted=1`, async (route) => {
    const response = await route.fetch({ url: library });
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
  const url = await startPreview(t);
  const page = await openPage(t);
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
});
