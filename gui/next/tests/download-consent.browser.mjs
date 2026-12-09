import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test(
  "#2093: stopped downloads can resume from History with consent, but unstarted downloads cannot",
  { timeout: 55_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/api/next/jobs*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "public-transfer",
              op: "ref/library",
              lane: "download",
              status: "cancelled",
              created: "2026-01-01",
              started: "2026-01-01",
              output_count: 0,
            },
            {
              id: "never-started",
              op: "ref/library",
              lane: "download",
              status: "cancelled",
              created: "2026-01-01",
              output_count: 0,
            },
          ],
        },
      })
    );
    const approvals = [];
    let mode = "low";
    await page.route("**/v1/jobs/public-transfer/rerun", async (route) => {
      const { approval } = route.request().postDataJSON();
      if (approval) {
        approvals.push(approval);
        await route.fulfill({ status: 202, json: { id: "resumed", status: "queued" } });
        return;
      }
      await route.fulfill({
        status: mode === "blocked" ? 403 : 409,
        json: {
          consent: {
            mode,
            approval: mode === "blocked" ? undefined : "fixture-approval",
            origins: ["https://public.example"],
            folders: ["/fixtures/references"],
            files: ["reference.fa.gz"],
          },
        },
      });
    });
    await page.goto(`${url}/next/jobs`);
    const history = page.getByRole("region", { name: "History" });
    await history.getByRole("listitem").last().waitFor();
    assert.equal(await history.getByText("Recovery options").count(), 1);
    await history.getByText("Recovery options").click();
    const resume = history.getByRole("button", { name: "Resume download…" });
    const dialog = page.getByRole("dialog", { name: "Resume this public download?" });
    await resume.click();
    await dialog.getByText("https://public.example", { exact: true }).waitFor(); // locator-guard: dynamic — runtime URL
    await dialog.getByText(/won’t send your samples or results/).waitFor();
    await dialog.getByText("/fixtures/references", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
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
    await page.emulateMedia({ colorScheme: "dark" });
    await resume.click();
    await dialog.waitFor();
    await page.screenshot({ path: `${captures}/download-consent-dark.png`, animations: "disabled" });
    await dialog.getByRole("button", { name: "Allow and resume" }).click();
    await page.getByText("Queued the new job.").waitFor();
    assert.deepEqual(approvals, ["fixture-approval"]);
  }
);
