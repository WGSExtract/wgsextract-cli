import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import test from "node:test";
import { fileURLToPath } from "node:url";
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

    // 2. Sidebar opens the shared form over the Library without changing its route.
    const navPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(navPage, origin);
    await navPage.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    const nav = navPage.getByRole("navigation", { name: "WGS Extract" });
    await nav.getByRole("link", { name: "Report issue", exact: true }).click();
    await navPage.locator(".report-issue-panel[open]").waitFor();
    assert.equal(new URL(navPage.url()).pathname, "/next/");
    await navPage.getByRole("heading", { name: "Report issue", level: 1 }).waitFor();
    await assertViewportPinned(navPage, "sidebar Report issue click");
    await navPage.close();

    // 3. Legacy /next/settings#report-issue redirects cleanly to /next/report-issue without viewport shift.
    const directPage = await browser.newPage({ viewport: { width: 1280, height: 700 } });
    await stubDesktopSettings(directPage, origin);
    await mockReportCapture(directPage);
    await directPage.goto(`${url}/next/settings#report-issue`, { waitUntil: "domcontentloaded" });
    await directPage.waitForURL(/\/next\/report-issue$/);
    await directPage.getByRole("heading", { name: "Report issue", level: 1 }).waitFor();
    await directPage.getByRole("link", { name: "Report issue", exact: true }).click();
    assert.equal(await directPage.evaluate(() => globalThis.__reportCaptures.length), 0);
    assert.equal(await directPage.locator(".report-issue-panel").count(), 0);
    assert.equal(await directPage.locator("form").count(), 1);
    await assertViewportPinned(directPage, "legacy #report-issue redirect");
    await directPage.close();
  }
);

test(
  "Report screenshot viewer opens locally by pointer and keyboard, traps focus and returns it on Escape",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    t.after(() => page.close());
    await stubDesktopSettings(page, new URL(url).origin);
    await page.goto(`${url}/next/report-issue`);
    const png = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      "base64"
    );
    await page.locator('input[type="file"]').setInputFiles([
      { name: "first.png", mimeType: "image/png", buffer: png },
      { name: "second.png", mimeType: "image/png", buffer: png },
    ]);
    const thumbnail = page.getByRole("button", { name: "View screenshot: first.png", exact: true });
    await thumbnail.waitFor();
    const source = await thumbnail.locator("img").getAttribute("src");
    assert.ok(source.startsWith("blob:"));
    await thumbnail.click();
    const dialog = page.getByRole("dialog", { name: "first.png", exact: true }); // locator-guard: dynamic — fixture-derived name, path or reference build label
    await dialog.waitFor();
    assert.equal(await dialog.locator("img").getAttribute("src"), source);
    await dialog.getByRole("button", { name: "Close", exact: true }).focus();
    await page.keyboard.press("Shift+Tab");
    assert.equal(
      await dialog.getByRole("button", { name: "Next screenshot" }).evaluate((el) => el === document.activeElement),
      true
    );
    await page.keyboard.press("Tab");
    assert.equal(
      await dialog.getByRole("button", { name: "Close", exact: true }).evaluate((el) => el === document.activeElement),
      true
    );
    await dialog.getByRole("button", { name: "Next screenshot" }).focus();
    await page.keyboard.press("Enter");
    const second = page.getByRole("dialog", { name: "second.png", exact: true }); // locator-guard: dynamic — fixture-derived name, path or reference build label
    await second.waitFor();
    assert.equal(
      await second.locator("img").getAttribute("src"),
      await page.locator(".screenshot-thumb").nth(1).getAttribute("src")
    );
    assert.equal(
      await second.getByRole("button", { name: "Previous screenshot" }).evaluate((el) => el === document.activeElement),
      true
    );
    await page.keyboard.press("Enter");
    assert.equal(
      await dialog.getByRole("button", { name: "Next screenshot" }).evaluate((el) => el === document.activeElement),
      true
    );
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    // The native close event clears the viewed shot and restores focus asynchronously.
    await page.waitForFunction(() => !document.querySelector(".screenshot-viewer")?.hasAttribute("aria-label"));
    assert.equal(await thumbnail.evaluate((el) => el === document.activeElement), true);
    for (const key of ["Enter", "Space"]) {
      await page.keyboard.press(key);
      await dialog.waitFor();
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      // The native close event clears the viewed shot and restores focus asynchronously.
      await page.waitForFunction(() => !document.querySelector(".screenshot-viewer")?.hasAttribute("aria-label"));
      assert.equal(await thumbnail.evaluate((el) => el === document.activeElement), true);
    }
    await page.getByRole("button", { name: "first.png", exact: true }).click(); // locator-guard: dynamic — fixture-derived name, path or reference build label
    await dialog.waitFor();
    for (const width of [1280, 390]) {
      await page.setViewportSize({ width, height: 800 });
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        await waitForLayoutSettled(page);
        const bounds = await dialog.boundingBox();
        assert.ok(
          bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= width && bounds.y + bounds.height <= 800
        );
        await page.screenshot({
          path: fileURLToPath(new URL(`../../../out/2907s/viewer-${width}-${theme}.png`, import.meta.url)),
        });
      }
    }
    await dialog.getByRole("button", { name: "Close", exact: true }).click();
    await dialog.waitFor({ state: "hidden" });
    // The native close event clears the viewed shot and restores focus asynchronously.
    await page.waitForFunction(() => !document.querySelector(".screenshot-viewer")?.hasAttribute("aria-label"));
    assert.equal(await thumbnail.evaluate((el) => el === document.activeElement), true);
  }
);

async function mockReportCapture(page, cancel = false, hold = false) {
  await page.addInitScript(
    ({ cancel, hold }) => {
      globalThis.__reportCaptures = [];
      globalThis.__cancelReportCapture = cancel;
      Object.defineProperty(globalThis.navigator, "mediaDevices", {
        configurable: true,
        value: {
          getDisplayMedia: async () => {
            globalThis.__reportCaptures.push({
              path: globalThis.location.pathname,
              panelOpen: Boolean(document.querySelector(".report-issue-panel[open]")),
              drawerOpen: Boolean(document.querySelector("#navigation-drawer[open]")),
            });
            if (hold) {
              await new Promise((resolve) => {
                globalThis.__releaseReportCapture = resolve;
              });
            }
            if (globalThis.__cancelReportCapture) throw new globalThis.DOMException("Cancelled", "NotAllowedError");
            const canvas = document.createElement("canvas");
            canvas.width = 640;
            canvas.height = 360;
            const context = canvas.getContext("2d");
            context.fillStyle = globalThis.__reportCaptures.length === 1 ? "#124578" : "#986532";
            context.fillRect(0, 0, canvas.width, canvas.height);
            return canvas.captureStream(30);
          },
        },
      });
    },
    { cancel, hold }
  );
}

test(
  "Report issue panel captures the underlying page, shares the editable form, retakes locally and confirms unsent drafts",
  { timeout: 90_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    t.after(() => page.close());
    await stubDesktopSettings(page, new URL(url).origin);
    await mockReportCapture(page);
    const originalPath = "/next/people/byron-3zxkr3/files/private-genome";
    await page.goto(`${url}${originalPath}?source=secret#secret`, { waitUntil: "domcontentloaded" });
    const opener = page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: "Report issue", exact: true });
    await opener.evaluate((el) => {
      el.click();
      el.click();
    });
    const panel = page.locator(".report-issue-panel");
    await panel.waitFor();
    await panel.locator(".screenshot-name").filter({ hasText: "screenshot-1" }).waitFor();
    assert.equal(new URL(page.url()).pathname, originalPath);
    assert.equal(await panel.locator("form").count(), 1);
    assert.equal(await panel.locator("#report-description").inputValue(), "Page: `/next/people/<person>/files/<file>`");
    assert.equal((await panel.locator("#report-description").inputValue()).includes("byron-3zxkr3"), false);
    assert.equal((await panel.locator("#report-description").inputValue()).includes("private-genome"), false);
    assert.deepEqual(await page.evaluate(() => globalThis.__reportCaptures), [
      { path: originalPath, panelOpen: false, drawerOpen: false },
    ]);
    const closeButton = panel.getByRole("button", { name: "Close", exact: true });
    const removeButton = panel.getByRole("button", { name: /Remove screenshot/ });
    await closeButton.focus();
    await page.keyboard.press("Shift+Tab");
    assert.equal(await removeButton.evaluate((el) => el === document.activeElement), true);
    await page.keyboard.press("Tab");
    assert.equal(await closeButton.evaluate((el) => el === document.activeElement), true);
    await panel.locator("#report-title").fill("Keep this draft");
    const originalImage = await panel.locator(".screenshot-thumb").getAttribute("src");
    await panel.getByRole("button", { name: "Retake screenshot", exact: true }).click();
    await page.waitForFunction(
      (previous) =>
        document.querySelector(".screenshot-thumb")?.getAttribute("src") !== previous &&
        document.querySelector(".report-issue-panel[open]"),
      originalImage
    );
    assert.equal(await panel.locator("#report-title").inputValue(), "Keep this draft");
    const retakenImage = await panel.locator(".screenshot-thumb").getAttribute("src");
    await page.evaluate(() => {
      globalThis.__cancelReportCapture = true;
    });
    await panel.getByRole("button", { name: "Retake screenshot", exact: true }).click();
    await panel.waitFor();
    assert.equal(await panel.locator(".screenshot-thumb").getAttribute("src"), retakenImage);
    assert.ok(
      (await page.evaluate(() => globalThis.__reportCaptures)).every(
        (capture) => !capture.panelOpen && !capture.drawerOpen
      )
    );
    await panel.locator(".screenshot-thumb-wrap").click();
    await page.locator(".screenshot-viewer[open]").waitFor();
    await page.keyboard.press("Escape");
    await page.locator(".screenshot-viewer").waitFor({ state: "hidden" });
    assert.equal(await panel.getAttribute("open"), "");
    await page.keyboard.press("Escape");
    await panel.getByRole("alertdialog").waitFor();
    await panel.getByRole("button", { name: "Keep editing", exact: true }).click();
    assert.equal(await panel.locator("#report-title").inputValue(), "Keep this draft");
    assert.equal(await panel.locator(".screenshot-thumb-wrap").evaluate((el) => el === document.activeElement), true);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        await waitForLayoutSettled(page);
        const bounds = await panel.boundingBox();
        assert.ok(
          bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= width && bounds.y + bounds.height <= 900
        );
        if (width === 390) assert.equal(bounds.width, width);
        await panel.evaluate((el) => {
          el.scrollTop = 0;
        });
        await page.screenshot({
          path: fileURLToPath(new URL(`../../../out/2907s/panel-${width}-${theme}.png`, import.meta.url)),
        });
      }
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.keyboard.press("Escape");
    await panel.getByRole("button", { name: "Discard draft", exact: true }).click();
    await panel.waitFor({ state: "hidden" });
    assert.equal(await opener.evaluate((el) => el === document.activeElement), true);
    await page.evaluate(() => {
      globalThis.__cancelReportCapture = false;
    });
    await opener.click();
    await panel.locator(".screenshot-card").waitFor();
    await panel.getByRole("button", { name: /Remove screenshot/ }).click();
    await page.keyboard.press("Escape");
    await panel.waitFor({ state: "hidden" });
    assert.equal(await opener.evaluate((el) => el === document.activeElement), true);
  }
);

test(
  "Report issue panel opens after capture cancellation and restores its mobile sidebar opener on empty-draft Escape",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    t.after(() => page.close());
    await stubDesktopSettings(page, new URL(url).origin);
    await mockReportCapture(page, true);
    await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
    await page.getByRole("button", { name: "Menu", exact: true }).click();
    const opener = page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: "Report issue", exact: true });
    await opener.click();
    const panel = page.locator(".report-issue-panel");
    await panel.waitFor();
    assert.equal(new URL(page.url()).pathname, "/next/settings");
    assert.equal(await panel.locator(".screenshot-card").count(), 0);
    assert.deepEqual(await page.evaluate(() => globalThis.__reportCaptures), [
      { path: "/next/settings", panelOpen: false, drawerOpen: false },
    ]);
    await page.keyboard.press("Escape");
    await panel.waitFor({ state: "hidden" });
    await page.locator("#navigation-drawer[open]").waitFor();
    assert.equal(await opener.evaluate((el) => el === document.activeElement), true);
  }
);

test(
  "Report issue panel retains one form and its draft when the desktop menu navigates to the full-page entry",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    t.after(() => page.close());
    await stubDesktopSettings(page, new URL(url).origin);
    await mockReportCapture(page, true);
    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page
      .getByRole("navigation", { name: "WGS Extract" })
      .getByRole("link", { name: "Report issue", exact: true })
      .click();
    const panel = page.locator(".report-issue-panel");
    await panel.waitFor();
    await panel.locator("#report-title").fill("Keep the existing panel");
    // The desktop menu navigates to this same full-page entry through the app router.
    await page.evaluate(() => {
      globalThis.history.pushState(null, "", "/next/report-issue");
      globalThis.dispatchEvent(new globalThis.PopStateEvent("popstate"));
    });
    await page.waitForURL(/\/next\/report-issue$/);
    assert.equal(await page.locator(".problem-report form").count(), 1);
    assert.equal(await page.locator(".report-issue-panel[open]").count(), 1);
    assert.equal(await panel.locator("#report-title").inputValue(), "Keep the existing panel");
    await panel.getByRole("button", { name: "Close", exact: true }).click();
    await panel.getByRole("button", { name: "Discard draft", exact: true }).click();
    await panel.waitFor({ state: "hidden" });
    await page.locator("main .problem-report form").waitFor();
    assert.equal(await page.locator(".problem-report form").count(), 1);
    assert.equal(await page.locator("#report-title").inputValue(), "");
  }
);

test("Report issue panel handles consecutive Escapes and native close without stranding the sidebar", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  t.after(() => page.close());
  await stubDesktopSettings(page, new URL(url).origin);
  await mockReportCapture(page, true);
  await page.goto(`${url}/next/settings`);
  const opener = page
    .getByRole("navigation", { name: "WGS Extract" })
    .getByRole("link", { name: "Report issue", exact: true });
  const panel = page.locator(".report-issue-panel");
  await opener.click();
  await panel.locator("#report-title").fill("Keep this draft after Escape");
  // Non-focusable panel text can leave keyboard focus on the document body.
  await page.evaluate(() => document.activeElement.blur());
  assert.equal(await page.evaluate(() => document.activeElement === document.body), true);
  await page.keyboard.press("Escape");
  await panel.getByRole("alertdialog").waitFor();
  // No pointer or other activation between these two Escapes.
  await page.keyboard.press("Escape");
  await panel.getByRole("alertdialog").waitFor({ state: "hidden" });
  assert.equal(await panel.getAttribute("open"), "");
  assert.equal(await panel.locator("#report-title").inputValue(), "Keep this draft after Escape");
  await page.evaluate(() => document.activeElement.blur());
  await page.keyboard.press("Escape");
  await panel.getByRole("alertdialog").waitFor();
  assert.equal(await panel.locator("#report-title").inputValue(), "Keep this draft after Escape");
  await panel.getByRole("button", { name: "Discard draft", exact: true }).click();
  await panel.waitFor({ state: "detached" });
  await opener.click();
  await panel.waitFor();
  // Native closes (not just cancel) must also clear the application state.
  await panel.evaluate((dialog) => dialog.close());
  await panel.waitFor({ state: "detached" });
  await opener.click();
  await panel.waitFor();
  assert.equal(await page.evaluate(() => globalThis.__reportCaptures.length), 3);
  await page.keyboard.press("Escape");
  await panel.waitFor({ state: "detached" });
});

test("Report issue panel confirms internal navigation, keeps cancelled drafts and treats opened reports as clean", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  t.after(() => page.close());
  await stubDesktopSettings(page, new URL(url).origin);
  await mockReportCapture(page, true);
  let previewFailed = true;
  let openFailed = true;
  await page.route("**/api/next/problem-report/preview", (route) =>
    route.fulfill(
      previewFailed
        ? { status: 500, json: { error: "Unavailable" } }
        : {
            json: {
              id: "panel-draft",
              title: "Panel draft",
              description: "Visible text",
              diagnostics: "Diagnostics",
              shortened: false,
            },
          }
    )
  );
  await page.route("**/api/next/problem-report/open", (route) =>
    route.fulfill(
      openFailed
        ? { status: 403, json: { error: "Network blocked", code: "network_disallowed" } }
        : { json: { ok: true } }
    )
  );
  await page.goto(`${url}/next/settings`);
  const opener = page
    .getByRole("navigation", { name: "WGS Extract" })
    .getByRole("link", { name: "Report issue", exact: true });
  const panel = page.locator(".report-issue-panel");
  await opener.click();
  await panel.locator("#report-title").fill("Navigate with confirmation");
  await panel.getByRole("button", { name: "Preview report", exact: true }).click();
  const setupLink = panel.locator('a[href="/next/setup"]');
  await setupLink.click();
  await panel.getByRole("alertdialog").waitFor();
  assert.equal(new URL(page.url()).pathname, "/next/settings");
  await panel.getByRole("button", { name: "Keep editing", exact: true }).click();
  assert.equal(await panel.locator("#report-title").inputValue(), "Navigate with confirmation");
  await setupLink.click();
  await panel.getByRole("button", { name: "Discard draft", exact: true }).click();
  await page.waitForURL(/\/next\/setup$/);
  await panel.waitFor({ state: "detached" });
  await page.goto(`${url}/next/settings`);
  previewFailed = false;
  await opener.click();
  await panel.locator("#report-title").fill("Network recovery");
  await panel.getByRole("button", { name: "Preview report", exact: true }).click();
  await panel.getByRole("button", { name: "Open a prefilled GitHub issue", exact: true }).click();
  await panel.getByRole("button", { name: "Open draft on GitHub", exact: true }).click();
  await panel.getByRole("link", { name: "Open Network settings", exact: true }).click();
  await panel.getByRole("button", { name: "Discard draft", exact: true }).click();
  await page.waitForURL(/\/next\/settings\/network$/);
  await panel.waitFor({ state: "detached" });
  openFailed = false;
  await opener.click();
  await panel.locator("#report-title").fill("Already opened");
  await panel.getByRole("button", { name: "Preview report", exact: true }).click();
  await panel.getByRole("button", { name: "Open a prefilled GitHub issue", exact: true }).click();
  await panel.getByRole("button", { name: "Open draft on GitHub", exact: true }).click();
  await panel
    .getByText("The draft opened in your browser. Review it there before submitting.", { exact: true })
    .waitFor();
  await page.keyboard.press("Escape");
  await panel.waitFor({ state: "detached" });
});

test("Report issue panel lazy load is preloaded during capture, has no layout fallback and clears state on failure", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  t.after(() => page.close());
  await stubDesktopSettings(page, new URL(url).origin);
  await mockReportCapture(page, true, true);
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  let releaseChunk;
  const chunkHeld = new Promise((resolve) => {
    releaseChunk = resolve;
  });
  let chunkRequested;
  const requested = new Promise((resolve) => {
    chunkRequested = resolve;
  });
  await page.route(/\/assets\/ReportIssuePanel-[^/]+\.js$/, async (route) => {
    chunkRequested();
    await chunkHeld;
    await route.abort();
  });
  await page.goto(`${url}/next/settings`);
  await page.getByRole("heading", { name: "Settings", exact: true }).waitFor();
  const before = await page.locator(".app").boundingBox();
  const precedingText = await page
    .locator(".app")
    .evaluate((el) => el.previousElementSibling?.textContent?.trim() ?? "");
  const opener = page
    .getByRole("navigation", { name: "WGS Extract" })
    .getByRole("link", { name: "Report issue", exact: true });
  await opener.click();
  await requested;
  assert.equal(await page.evaluate(() => globalThis.__reportCaptures.length), 1);
  await page.waitForFunction(() => typeof globalThis.__releaseReportCapture === "function");
  await page.evaluate(() => globalThis.__releaseReportCapture());
  // Wait for capture completion and the lazy fallback without releasing the chunk.
  await waitForLayoutSettled(page);
  assert.equal(await page.locator(".report-issue-panel").count(), 0);
  assert.deepEqual(await page.locator(".app").boundingBox(), before);
  assert.equal(
    await page.locator(".app").evaluate((el) => el.previousElementSibling?.textContent?.trim() ?? ""),
    precedingText
  );
  await opener.evaluate((el) => el.blur());
  releaseChunk();
  // Focus restoration runs only after the failed snippet clears reportPanel.
  await page.waitForFunction(() => document.activeElement?.getAttribute("href") === "/next/report-issue");
  await opener.click();
  assert.equal(await page.evaluate(() => globalThis.__reportCaptures.length), 2);
  assert.deepEqual(pageErrors, []);
});

test("unreadable batch privacy warning leads the report preview", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  t.after(() => page.close());
  await stubDesktopSettings(page, new URL(url).origin);
  const warning =
    "WARNING: Sample names from <path>/<file>.csv could not be redacted. Check this report before sharing.";
  await page.route("**/api/next/problem-report/preview", (route) =>
    route.fulfill({
      json: {
        id: "privacy-draft",
        title: "Failed workflow",
        description: "Details",
        diagnostics: `> ${warning}\n\n### Run\nExisting evidence`,
        shortened: false,
        privacy_warnings: [warning],
      },
    })
  );
  await page.goto(`${url}/next/settings`);
  await page.locator('nav a[href*="report-issue"]').click();
  await page.locator('.problem-report form button[type="submit"]').click();
  const field = page.locator("#report-preview");
  await field.waitFor();
  assert.equal(await page.locator('.report-preview [role="alert"]').textContent(), warning);
  assert.ok((await field.inputValue()).startsWith(`> ${warning}`));
});
