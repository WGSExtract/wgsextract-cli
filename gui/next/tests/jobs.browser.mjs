import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w2/", import.meta.url));

test("Jobs renders live mock progress, confirmation, reconnect and saved results", { timeout: 55_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const mutations = [];
  page.on("request", (request) => { if (request.method() !== "GET") mutations.push(request.url()); });

  await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.goto(`${url}/next/#jobs`);
  await page.getByRole("heading", { name: "No jobs yet" }).waitFor();
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/jobs-empty-light.png`, animations: "disabled" });
  await page.unroute("**/v1/jobs?detail=1");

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
