import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, waitForLayoutSettled } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function stubDesktopSettings(page, origin) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(
    (address) => address.origin !== origin,
    (route) => route.abort()
  );
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "1.0.0",
        setupRevision: 4,
        workspace: "/fixture",
        bundleWorkspace: "/fixture/app",
        path: "/fixture/config.toml",
        target: "/fixture/config.toml",
        network: { mode: "full", consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false },
        values: { output_directory: "", temp_directory: "", keep_awake: false },
      },
    })
  );
}

async function assertViewportPinned(page, label) {
  await waitForLayoutSettled(page);
  await assertMainFits(page);

  const metrics = await page.evaluate(() => {
    const app = document.querySelector(".app");
    const sidebar = document.querySelector(".sidebar");
    const main = document.querySelector("main");
    const htmlStyle = globalThis.getComputedStyle(document.documentElement);
    const bodyStyle = globalThis.getComputedStyle(document.body);
    const appRect = app?.getBoundingClientRect();
    const sidebarRect = sidebar?.getBoundingClientRect();
    const mainRect = main?.getBoundingClientRect();
    return {
      windowScrollY: globalThis.scrollY,
      htmlScrollTop: document.documentElement.scrollTop,
      bodyScrollTop: document.body.scrollTop,
      htmlOverflowY: htmlStyle.overflowY,
      bodyOverflowY: bodyStyle.overflowY,
      mainScrollTop: main?.scrollTop ?? 0,
      mainScrollHeight: main?.scrollHeight ?? 0,
      mainClientHeight: main?.clientHeight ?? 0,
      appTop: appRect?.top ?? -1,
      appBottom: appRect?.bottom ?? -1,
      sidebarTop: sidebarRect?.top ?? -1,
      sidebarBottom: sidebarRect?.bottom ?? -1,
      mainTop: mainRect?.top ?? -1,
      mainBottom: mainRect?.bottom ?? -1,
    };
  });

  assert.equal(metrics.htmlOverflowY, "clip", `${label}: html overflow-y should be clip`);
  assert.equal(metrics.bodyOverflowY, "clip", `${label}: body overflow-y should be clip`);
  assert.equal(metrics.windowScrollY, 0, `${label}: window.scrollY must stay 0`);
  assert.equal(metrics.htmlScrollTop, 0, `${label}: documentElement.scrollTop must stay 0`);
  assert.equal(metrics.bodyScrollTop, 0, `${label}: body.scrollTop must stay 0`);
  assert.equal(metrics.appTop, 0, `${label}: .app top must stay pinned at 0`);
  assert.equal(metrics.sidebarTop, 0, `${label}: .sidebar top must stay pinned at 0`);
  assert.ok(
    Math.abs(metrics.sidebarBottom - metrics.appBottom) <= 0.5,
    `${label}: .sidebar bottom (${metrics.sidebarBottom}) must align with .app bottom (${metrics.appBottom}) with no blank gap`
  );
  return metrics;
}

test(
  "Settings hash navigation and Report issue route scroll only <main> and never displace the viewport or sidebar",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const origin = new URL(url).origin;
    const browser = await launchBrowser(t);

    // 1. Direct-load /next/settings#network at a viewport where Settings overflows <main>.
    const hashPage = await browser.newPage({ viewport: { width: 1280, height: 600 } });
    await stubDesktopSettings(hashPage, origin);
    await hashPage.goto(`${url}/next/settings#network`, { waitUntil: "domcontentloaded" });
    await hashPage.locator("#network").waitFor();
    await hashPage.waitForFunction(() => {
      const main = document.querySelector("main");
      return Boolean(main && main.scrollTop > 0);
    });
    const hashMetrics = await assertViewportPinned(hashPage, "settings #network hash load");
    assert.ok(
      hashMetrics.mainScrollHeight > hashMetrics.mainClientHeight && hashMetrics.mainScrollTop > 0,
      `settings #network: <main> must scroll internally (scrollTop=${hashMetrics.mainScrollTop})`
    );
    const networkRect = await hashPage.locator("#network").boundingBox();
    assert.ok(
      networkRect && networkRect.y >= hashMetrics.mainTop - 1 && networkRect.y < hashMetrics.mainBottom,
      "settings #network: #network heading must be visible inside <main>"
    );

    // Programmatic attempts to scroll the document viewport remain clipped at 0.
    await hashPage.evaluate(() => {
      globalThis.scrollTo(0, 200);
      document.documentElement.scrollTop = 200;
      document.body.scrollTop = 200;
    });
    const afterAttempt = await hashPage.evaluate(() => ({
      windowScrollY: globalThis.scrollY,
      htmlScrollTop: document.documentElement.scrollTop,
      bodyScrollTop: document.body.scrollTop,
    }));
    assert.deepEqual(afterAttempt, { windowScrollY: 0, htmlScrollTop: 0, bodyScrollTop: 0 });
    await hashPage.close();

    // 2. Click sidebar "Report issue" link and verify /next/report-issue keeps viewport pinned.
    const navPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(navPage, origin);
    await navPage.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const nav = navPage.getByRole("navigation", { name: "WGS Extract" });
    await nav.getByRole("link", { name: "Report issue", exact: true }).click();
    await navPage.waitForURL(/\/next\/report-issue$/);
    await navPage.getByRole("heading", { name: "Report issue", level: 1 }).waitFor();
    await assertViewportPinned(navPage, "sidebar Report issue click");
    await navPage.close();

    // 3. Legacy /next/settings#report-issue redirects cleanly to /next/report-issue without viewport shift.
    const directPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(directPage, origin);
    await directPage.goto(`${url}/next/settings#report-issue`, { waitUntil: "domcontentloaded" });
    await directPage.waitForURL(/\/next\/report-issue$/);
    await directPage.getByRole("heading", { name: "Report issue", level: 1 }).waitFor();
    await assertViewportPinned(directPage, "legacy #report-issue redirect");
    await directPage.close();
  }
);
