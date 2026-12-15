import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const workspace = "/fixture/workspace";
const config = `${workspace}/config.toml`;

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withSettingsPage(t, options, fn) {
  const { locale = "en-US", remote = false } = options;
  const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);
  const origin = new URL(url).origin;
  const context = await browser.newContext({ viewport: { width: 1200, height: 900 }, locale });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    await context.route(
      (address) => address.origin !== origin,
      (route) => route.abort()
    );
    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const allowedRoots = [];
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
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    result = await fn(page);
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
        "Settings removals page failed during teardown"
      );
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Settings removals page teardown failed");
  }
  return result;
}

test("#2652: Settings omits the removed Allow confirmed removals toggle and restart notice", async (t) => {
  await withSettingsPage(t, {}, async (page) => {
    await page.getByRole("heading", { name: "Settings", exact: true }).waitFor();
    assert.equal(await page.locator(".allow-removals-setting").count(), 0);
    assert.equal(await page.getByRole("checkbox", { name: /Allow confirmed removals/ }).count(), 0);
    await assertMainFits(page);
  });
});
