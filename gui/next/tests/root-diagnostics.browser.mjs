import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("linked library roots explain the real folder without hiding healthy people", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1000, height: 720 } });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/v1/library*", (route) =>
    route.fulfill({
      json: {
        people: [{ id: "a".repeat(32), name: "Synthetic Person", files: [] }],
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
    .getByRole("link", { name: "Synthetic Person", exact: true })
    .waitFor(); // locator-guard: dynamic — synthetic fixture name
  if (process.env.ROOT_DIAGNOSTIC_SCREENSHOT) await page.screenshot({ path: process.env.ROOT_DIAGNOSTIC_SCREENSHOT });
  const notices = page.getByRole("alert");
  assert.match(
    await notices.allTextContents().then((items) => items.join(" ")),
    /Choose the real folder instead: \/private\/tmp\/synthetic/
  );
  assert.match(await notices.allTextContents().then((items) => items.join(" ")), /folder is missing/);
  assert.match(await notices.allTextContents().then((items) => items.join(" ")), /folder cannot be read/);
});
