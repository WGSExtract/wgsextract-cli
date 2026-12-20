import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2785: App disk polling refreshes immediately when the window becomes visible", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
    globalThis.testHidden = true;
    Object.defineProperty(document, "hidden", { get: () => globalThis.testHidden });
  });
  let reads = 0;
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { version: "empty", people: [], unassigned: [], unlisted: [], truncated: false } })
  );
  await page.route("**/v1/disks", (route) => {
    reads += 1;
    return route.fulfill({ json: { disks: [] } });
  });
  await page.goto(`${url}/next/`);
  await page.locator("#app[data-state='ready']").waitFor();
  await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
  const initialReads = reads;
  await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 1_000));
  await page.clock.fastForward(10_000);
  assert.equal(reads, initialReads);
  const refreshed = page.waitForResponse("**/v1/disks", { timeout: 5_000 });
  await page.evaluate(() => {
    globalThis.testHidden = false;
    document.dispatchEvent(new globalThis.Event("visibilitychange"));
  });
  await refreshed;
  assert.equal(reads, initialReads + 1);
  await page.evaluate(() => {
    globalThis.testHidden = true;
    document.dispatchEvent(new globalThis.Event("visibilitychange"));
  });
  await page.clock.fastForward(10_000);
  assert.equal(reads, initialReads + 1);
});
