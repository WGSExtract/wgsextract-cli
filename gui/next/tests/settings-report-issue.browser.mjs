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

async function assertReportIssuePinnedInsideMain(page, label) {
  const reportDisclosure = page.locator("details#report-issue");
  await reportDisclosure.waitFor();
  await page.waitForFunction(() => {
    const details = document.querySelector("details#report-issue");
    const main = document.querySelector("main");
    return Boolean(details && details.hasAttribute("open") && main && main.scrollTop > 0);
  });
  await waitForLayoutSettled(page);
  await assertMainFits(page);

  const metrics = await page.evaluate(() => {
    const app = document.querySelector(".app");
    const sidebar = document.querySelector(".sidebar");
    const main = document.querySelector("main");
    const details = document.querySelector("details#report-issue");
    const summary = details?.querySelector("summary");
    const htmlStyle = globalThis.getComputedStyle(document.documentElement);
    const bodyStyle = globalThis.getComputedStyle(document.body);
    const appRect = app?.getBoundingClientRect();
    const sidebarRect = sidebar?.getBoundingClientRect();
    const mainRect = main?.getBoundingClientRect();
    const detailsRect = details?.getBoundingClientRect();
    const summaryRect = summary?.getBoundingClientRect();
    return {
      windowScrollY: globalThis.scrollY,
      htmlScrollTop: document.documentElement.scrollTop,
      bodyScrollTop: document.body.scrollTop,
      htmlOverflowY: htmlStyle.overflowY,
      bodyOverflowY: bodyStyle.overflowY,
      mainScrollTop: main?.scrollTop ?? 0,
      mainScrollHeight: main?.scrollHeight ?? 0,
      mainClientHeight: main?.clientHeight ?? 0,
      detailsOpen: details instanceof globalThis.HTMLDetailsElement ? details.open : false,
      appTop: appRect?.top ?? -1,
      appBottom: appRect?.bottom ?? -1,
      sidebarTop: sidebarRect?.top ?? -1,
      sidebarBottom: sidebarRect?.bottom ?? -1,
      mainTop: mainRect?.top ?? -1,
      mainBottom: mainRect?.bottom ?? -1,
      detailsTop: detailsRect?.top ?? -1,
      detailsBottom: detailsRect?.bottom ?? -1,
      summaryTop: summaryRect?.top ?? -1,
      summaryBottom: summaryRect?.bottom ?? -1,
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
  assert.equal(metrics.detailsOpen, true, `${label}: #report-issue disclosure must be open`);
  assert.ok(
    metrics.mainScrollHeight > metrics.mainClientHeight && metrics.mainScrollTop > 0,
    `${label}: <main> must scroll internally to reveal #report-issue (scrollTop=${metrics.mainScrollTop}, scrollHeight=${metrics.mainScrollHeight}, clientHeight=${metrics.mainClientHeight})`
  );
  assert.ok(
    metrics.summaryTop >= metrics.mainTop - 1 && metrics.summaryBottom <= metrics.mainBottom + 1,
    `${label}: #report-issue summary (${metrics.summaryTop}..${metrics.summaryBottom}) must be visible inside <main> (${metrics.mainTop}..${metrics.mainBottom})`
  );
  assert.ok(
    metrics.detailsBottom > metrics.mainTop && metrics.detailsTop < metrics.mainBottom,
    `${label}: #report-issue (${metrics.detailsTop}..${metrics.detailsBottom}) must be visible inside <main> (${metrics.mainTop}..${metrics.mainBottom})`
  );
}

test(
  "Report issue hash navigation scrolls only <main> and never displaces the viewport or sidebar",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const origin = new URL(url).origin;
    const browser = await launchBrowser(t);

    // 1. Click sidebar "Report issue" link from Library at a viewport where Settings overflows <main>.
    const navPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(navPage, origin);
    await navPage.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const nav = navPage.getByRole("navigation", { name: "WGS Extract" });
    await nav.getByRole("link", { name: "Report issue", exact: true }).click();
    await navPage.waitForFunction(() => globalThis.location.hash === "#report-issue");
    await assertReportIssuePinnedInsideMain(navPage, "sidebar click");

    // Programmatic attempts to scroll the document viewport remain clipped at 0.
    await navPage.evaluate(() => {
      globalThis.scrollTo(0, 200);
      document.documentElement.scrollTop = 200;
      document.body.scrollTop = 200;
    });
    const afterAttempt = await navPage.evaluate(() => ({
      windowScrollY: globalThis.scrollY,
      htmlScrollTop: document.documentElement.scrollTop,
      bodyScrollTop: document.body.scrollTop,
    }));
    assert.deepEqual(afterAttempt, { windowScrollY: 0, htmlScrollTop: 0, bodyScrollTop: 0 });
    await navPage.close();

    // 2. Direct-load /next/settings#report-issue.
    const directPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(directPage, origin);
    await directPage.goto(`${url}/next/settings#report-issue`, { waitUntil: "domcontentloaded" });
    await assertReportIssuePinnedInsideMain(directPage, "direct hash load");
    await directPage.close();
  }
);
