import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("linked library roots explain the real folder without hiding healthy people", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1000, height: 720 } });
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  let libraryReads = 0;
  await page.route("**/v1/library*", (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "a".repeat(32),
            name: ++libraryReads === 1 ? "Synthetic Person" : "Refreshed Person",
            files: [
              {
                id: "f".repeat(64),
                name: "synthetic.bam",
                kind: "BAM",
                size_bytes: 10,
                status: "ready",
                sex_pending: true,
              },
            ],
          },
        ],
        unassigned: [],
        unlisted: [],
        version: "test",
        root_diagnostics: [
          { root: "/tmp/synthetic", reason: "link", suggested_folder: "/private/tmp/synthetic" },
          { root: "/data/missing", reason: "missing" },
          { root: "/data/unreadable", reason: "unreadable" },
        ],
      },
    })
  );
  await page.goto(`${url}/next/`);
  await page
    .getByRole("table", { name: "Library", exact: true })
    .getByRole("link", { name: "Synthetic Person", exact: true }) // locator-guard: dynamic — synthetic fixture name
    .waitFor();
  if (process.env.ROOT_DIAGNOSTIC_SCREENSHOT) await page.screenshot({ path: process.env.ROOT_DIAGNOSTIC_SCREENSHOT });
  const notices = page.getByRole("alert");
  assert.match(
    await notices.allTextContents().then((items) => items.join(" ")),
    /Choose the real folder instead: \/private\/tmp\/synthetic/
  );
  assert.match(await notices.allTextContents().then((items) => items.join(" ")), /folder is missing/);
  assert.match(await notices.allTextContents().then((items) => items.join(" ")), /folder cannot be read/);
  const original = await notices.first().elementHandle();
  await page.clock.fastForward(3_000);
  await page
    .getByRole("table", { name: "Library", exact: true })
    .getByRole("link", { name: "Refreshed Person", exact: true }) // locator-guard: dynamic — synthetic fixture name
    .waitFor();
  assert.equal(
    await original.evaluate((node) => node.isConnected),
    true,
    "unchanged alerts retain their DOM nodes after metadata refresh"
  );
  await original.dispose();
});
