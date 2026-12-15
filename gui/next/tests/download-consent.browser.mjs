import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const captures = fileURLToPath(new URL("../../../out/w2c/", import.meta.url));

const HISTORY_JOBS = [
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
];

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withDownloadConsentPage(browser, url, { colorScheme }, fn) {
  const origin = new URL(url).origin;
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    await context.route(/^https?:\/\//, (route) => {
      if (new URL(route.request().url()).origin !== origin) return route.abort();
      return route.continue();
    });
    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: HISTORY_JOBS } }));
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
    result = await fn({
      page,
      approvals,
      setMode: (nextMode) => {
        mode = nextMode;
      },
    });
  } catch (error) {
    primaryError = error;
    hasPrimaryError = true;
  } finally {
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError(
        [primaryError, ...teardownErrors],
        "Download consent page failed during teardown"
      );
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Download consent page teardown failed");
  }
  return result;
}

test(
  "#2093: stopped downloads can resume from History with consent, but unstarted downloads cannot",
  { timeout: 55_000 },
  async (t) => {
    const [url, browser] = await runConcurrent([
      startPreview(t),
      launchBrowser(t),
      mkdir(captures, { recursive: true }),
    ]);

    await withDownloadConsentPage(browser, url, { colorScheme: "light" }, async ({ page, approvals, setMode }) => {
      await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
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
      await page.screenshot({ path: `${captures}/download-consent-light.png`, animations: "disabled" });
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      assert.deepEqual(approvals, []);
      setMode("blocked");
      await resume.click();
      await dialog.getByRole("link", { name: "Open Settings" }).waitFor();
      assert.equal(await dialog.getByRole("button", { name: "Allow and resume" }).count(), 0);
      await cancel.click();
      setMode("low");
      await page.emulateMedia({ colorScheme: "dark" });
      await resume.click();
      await dialog.waitFor();
      await page.screenshot({ path: `${captures}/download-consent-dark.png`, animations: "disabled" });
      await dialog.getByRole("button", { name: "Allow and resume" }).click();
      await page.getByText("Queued the new job.").waitFor();
      assert.deepEqual(approvals, ["fixture-approval"]);
    });
  }
);
