import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";
import { startPreview } from "./preview.mjs";

test("#1992: download consent lists recipients, can be cancelled, and respects Off", { timeout: 55_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  await page.addInitScript(() => { globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential"; });
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [{
    id: "public-transfer", op: "ref/library", lane: "download", status: "failed",
    created: "2026-01-01", started: "2026-01-01", output_count: 0,
  }] } }));
  const approvals = [];
  let mode = "low";
  await page.route("**/v1/jobs/public-transfer/rerun", async (route) => {
    const { approval } = route.request().postDataJSON();
    if (approval) {
      approvals.push(approval);
      await route.fulfill({ status: 202, json: { id: "resumed", status: "queued" } });
      return;
    }
    await route.fulfill({ status: mode === "blocked" ? 403 : 409, json: { consent: {
      mode, approval: mode === "blocked" ? undefined : "fixture-approval", origins: ["https://public.example"],
      folders: ["/fixtures/references"], files: ["reference.fa.gz"],
    } } });
  });
  await page.goto(`${url}/next/#jobs`);
  const resume = page.getByRole("button", { name: "Resume download…" });
  const dialog = page.getByRole("dialog", { name: "Resume this public download?" });
  await resume.click();
  await dialog.getByText("https://public.example", { exact: true }).waitFor();
  await dialog.getByText(/won’t send your samples or results/).waitFor();
  await dialog.getByText("/fixtures/references", { exact: true }).waitFor();
  const cancel = dialog.getByRole("button", { name: "Cancel" });
  assert.equal(await cancel.evaluate((button) => document.activeElement === button), true);
  const captures = fileURLToPath(new URL("../../../out/w2c/", import.meta.url));
  await mkdir(captures, { recursive: true });
  await page.screenshot({ path: `${captures}/download-consent-light.png`, animations: "disabled" });
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.deepEqual(approvals, []);
  mode = "blocked";
  await resume.click();
  await dialog.getByRole("link", { name: "Open Settings" }).waitFor();
  assert.equal(await dialog.getByRole("button", { name: "Allow and resume" }).count(), 0);
  await cancel.click();
  mode = "low";
  await page.getByLabel("Color theme").selectOption("dark");
  await resume.click();
  await dialog.waitFor();
  await page.screenshot({ path: `${captures}/download-consent-dark.png`, animations: "disabled" });
  await dialog.getByRole("button", { name: "Allow and resume" }).click();
  await page.getByText("The server accepted the new job.").waitFor();
  assert.deepEqual(approvals, ["fixture-approval"]);
});
