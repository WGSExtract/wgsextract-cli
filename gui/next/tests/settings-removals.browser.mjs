import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const workspace = "/fixture/workspace";
const config = `${workspace}/config.toml`;

async function openSettings(t, options = {}) {
  const { locale = "en-US", remote = false } = options;
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 }, locale });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(
    (address) => address.origin !== new URL(url).origin,
    (route) => route.abort()
  );
  let allowedRoots = [];
  await page.route("**/api/next/settings/storage", (route) => route.fulfill({ json: { placement: {} } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        workspace,
        bundleWorkspace: "/fixture/app",
        path: config,
        target: config,
        workspaceRevision: "rev-2652",
        displayPath: "{{usersWorkspace}}/config.toml",
        allowedRoots,
        allowedRootLabels: allowedRoots,
        remote,
        values: {
          keep_awake: false,
          atomic_outputs: false,
          server_max_jobs: 1,
        },
        ui: "next",
        network: { mode: "off", consent: "deferred", allowUpdateChecks: false },
      },
    })
  );
  await page.goto(`${url}/next/settings`);
  return {
    page,
    getAllowedRoots: () => allowedRoots,
    setAllowedRoots: (next) => {
      allowedRoots = next;
    },
  };
}

test("#2652: Settings omits the removed Allow confirmed removals toggle and restart notice", async (t) => {
  const { page } = await openSettings(t);
  await page.getByRole("heading", { name: "Settings", exact: true }).waitFor();
  assert.equal(await page.locator(".allow-removals-setting").count(), 0);
  assert.equal(await page.getByRole("checkbox", { name: /Allow confirmed removals/ }).count(), 0);
  await assertMainFits(page);
});
