import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/next-home/", import.meta.url));

test("Home shows the v2 library, updates measured progress, and renders both themes", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  await page.route("**/v1/disks", (route) => route.fulfill({ status: 404 }));
  await page.route("**/v1/library", (route) => route.abort(), { times: 1 });
  await page.goto(`${url}/next/`);
  await page.getByRole("alert").waitFor();
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByRole("table").getByText("Not assigned").waitFor();
  assert.match(await page.locator("main").textContent(), /GRCh38 · hs38/);
  const { people } = await (await fetch(`${url}/v1/library`)).json();
  const fixture = people.flatMap((person) => person.files)
    .find((file) => file.tag === "BAM" && file.kind !== file.tag && file.size_gb >= 1 && file.size_gb < 1000);
  const row = page.getByRole("row").filter({ has: page.getByText(fixture.name, { exact: true }) });
  assert.equal(await row.getByText("BAM", { exact: true }).count(), 1);
  assert.equal(await row.getByRole("cell").nth(3).textContent(),
    new Intl.NumberFormat("en", { style: "unit", unit: "gigabyte", maximumFractionDigits: 1 }).format(fixture.size_gb));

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

  await page.route("**/v1/library", (route) => route.fulfill({ status: 404 }));
  await page.reload();
  await page.getByText("The local job server doesn’t provide a library yet.").waitFor();
  assert.equal(await page.getByRole("button", { name: "Try again" }).count(), 0);
});
