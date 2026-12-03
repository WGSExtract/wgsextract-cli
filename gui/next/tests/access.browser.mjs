import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4-viewer/", import.meta.url));

test("Phone access shows no pairing controls and the demo viewer does not pretend to have local tracks", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const remote = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) remote.push(request.url()); });
  await page.goto(`${url}/next/#phone`);
  const phone = page.getByRole("link", { name: "Phone access" });
  await page.getByRole("heading", { name: "Phone access" }).waitFor();
  assert.equal(await phone.getAttribute("aria-current"), "page");
  await page.getByText("Not available yet").waitFor();
  await page.getByText(/no public port forwarding or cloud relay/).waitFor();
  assert.equal(await page.locator("main").getByRole("button").count(), 0);
  assert.equal(await page.getByRole("switch").count(), 0);

  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/phone-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.screenshot({ path: `${output}/phone-dark.png`, animations: "disabled" });
  await page.getByRole("link", { name: "Genome viewer" }).click();
  await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
  await page.getByText(/available in the installed app/).waitFor();
  assert.equal(await page.getByRole("link", { name: "Open genome viewer" }).count(), 0);
  assert.deepEqual(remote, []);
});
