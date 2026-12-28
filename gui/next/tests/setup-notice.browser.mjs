import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const noticeText = "The analysis tools need Setup. Run Setup to finish preparing WGS Extract.";

async function fixture(t, { offline = false, ready = false, consent = "accepted", controlledClock = false } = {}) {
  const url = await startPreview(t, [], {}, { dev: true });
  const browser = await launchBrowser(t);
  const state = {
    revision: 1,
    steps: [{ id: "install", label: "Install" }],
    cliRuntimeReady: ready,
    cliRuntimeManaged: true,
    running: false,
  };
  let reads = 0;
  const noticeReads = [];
  async function open(path = "library") {
    const page = await browser.newPage();
    if (controlledClock) {
      const time = new Date("2024-01-01T00:00:00Z");
      await page.clock.install({ time });
      await page.clock.pauseAt(time);
    }
    page.setDefaultTimeout(10000);
    t.after(() => page.close());
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          network: { mode: offline ? "off" : "full", consent, detectedCost: "unconstrained" },
          values: { keep_awake: false },
          setupRevision: 1,
          workspaceRevision: "1",
        },
      })
    );
    await page.route("**/api/next/setup", (route) => {
      reads += 1;
      if (route.request().postDataJSON().metadataOnly) noticeReads.push(new URL(page.url()).pathname);
      return route.fulfill({ json: state });
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "fixture", people: [], unassigned: [] } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    const checked = consent === "pending" ? undefined : page.waitForResponse("**/api/next/setup");
    await page.goto(`${url}/next/${path}`);
    await checked;
    return page;
  }
  return { open, state, reads: () => reads, noticeReads };
}

test(
  "#3017 stale tools show one shell notice, keyboard Setup link, and refresh across windows",
  { timeout: 60000 },
  async (t) => {
    const { open, state } = await fixture(t);
    const page = await open();
    const other = await open("settings");
    const notice = page.locator(".setup-notice");
    await notice.getByText(noticeText, { exact: true }).waitFor();
    await other.locator(".setup-notice").waitFor();
    assert.equal(await notice.count(), 1);
    assert.match(page.url(), /\/library$/);
    await mkdir("../../out/3017", { recursive: true });
    for (const colorScheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme });
      await page.screenshot({ path: `../../out/3017/setup-notice-${colorScheme}.png` });
    }
    const link = notice.getByRole("link", { name: "Open Setup" });
    await link.focus();
    await link.press("Enter");
    await page.waitForURL("**/next/setup");
    assert.equal(await page.locator(".setup-notice").count(), 0, "Setup already explains the required work");
    const started = Promise.withResolvers();
    const finish = Promise.withResolvers();
    t.after(() => finish.resolve());
    await page.route("**/api/setup/stream", async (route) => {
      state.running = true;
      started.resolve();
      await finish.promise;
      state.running = false;
      state.cliRuntimeReady = true;
      await route.fulfill({
        contentType: "application/x-ndjson",
        body: JSON.stringify({ type: "complete", result: { status: "ok" } }) + "\n",
      });
    });
    await page.getByRole("button", { name: "Run Setup", exact: true }).click();
    await started.promise;
    await other.locator(".setup-notice").waitFor({ state: "hidden" });
    finish.resolve();
    await page.getByRole("status").filter({ hasText: "Setup complete." }).waitFor();
    const checked = other.waitForResponse("**/api/next/setup");
    await other.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await checked;
    assert.equal(await other.locator(".setup-notice").count(), 0);
  }
);

test(
  "#3017 offline, failed and cancelled Setup keep a recoverable notice; healthy and first launch do not",
  { timeout: 60000 },
  async (t) => {
    const { open, state } = await fixture(t, { offline: true });
    const page = await open("settings");
    const notice = page.locator(".setup-notice");
    await notice.waitFor();
    await notice
      .getByText("Setup needs network access. You can still browse your library and saved results.")
      .waitFor();
    for (const lastRun of ["failed", undefined]) {
      state.lastRun = lastRun;
      state.running = true;
      await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
      await notice.waitFor({ state: "hidden" });
      state.running = false;
      await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
      await notice.waitFor();
    }
    state.cliRuntimeReady = true;
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await notice.waitFor({ state: "hidden" });
    const healthy = await open();
    await healthy.getByRole("banner").waitFor();
    assert.equal(await healthy.locator(".setup-notice").count(), 0);
    state.cliRuntimeReady = false;
    state.cliRuntimeManaged = false;
    const developer = await open("settings");
    assert.equal(
      await developer.locator(".setup-notice").count(),
      0,
      "chosen Python/developer runtime is not managed by Setup"
    );
    const first = await fixture(t, { consent: "pending" });
    const firstPage = await first.open("settings");
    await firstPage.getByRole("banner").waitFor();
    assert.equal(await firstPage.locator(".setup-notice").count(), 0);
  }
);

test(
  "#3017 healthy notice status waits for focus; needed and running poll until ready",
  { timeout: 30000 },
  async (t) => {
    const { open, state, reads } = await fixture(t, { ready: true, controlledClock: true });
    const page = await open("settings");
    const notice = page.locator(".setup-notice");
    await page.getByRole("banner").waitFor();
    const initialReads = reads();
    await page.clock.runFor(15000);
    assert.equal(reads(), initialReads, "healthy installations do not poll on a timer");

    state.cliRuntimeReady = false;
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await notice.waitFor();
    assert.equal(reads(), initialReads + 1, "focus still refreshes a paused notice");

    state.running = true;
    await page.clock.runFor(5000);
    await notice.waitFor({ state: "hidden" });
    assert.equal(reads(), initialReads + 2);

    state.running = false;
    state.cliRuntimeReady = true;
    const checked = page.waitForResponse("**/api/next/setup");
    await page.clock.runFor(5000);
    await checked;
    assert.equal(reads(), initialReads + 3, "running Setup keeps polling until ready");
    await page.clock.runFor(15000);
    assert.equal(reads(), initialReads + 3, "completion pauses polling again without a reload");
    assert.equal(await notice.count(), 0);
  }
);

test(
  "#3017 deferred first install, repair advice and unrelated settings preserve the notice",
  { timeout: 30000 },
  async (t) => {
    const { open, state, reads } = await fixture(t, { consent: "deferred", controlledClock: true });
    const page = await open("settings");
    const notice = page.locator(".setup-notice");
    await notice.getByText(noticeText, { exact: true }).waitFor();
    const element = await notice.elementHandle();
    const before = reads();
    await page.route("**/api/next/settings/save", (route) => route.fulfill({ json: { values: { keep_awake: true } } }));
    await page.locator("#desktop-awake").check();
    await page.locator('form button[type="submit"]').click();
    await page.getByRole("status").filter({ hasText: "Settings saved" }).waitFor();
    assert.equal(
      await element.evaluate((node) => node.isConnected),
      true,
      "unrelated settings must not recreate the status region"
    );
    assert.equal(reads(), before, "unrelated settings must not refresh Setup status");
    state.cliRuntimeErrorCode = "setup_required";
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await notice
      .getByText("WGS Extract couldn’t start its bundled programs. Open Setup to check the installation.", {
        exact: true,
      })
      .waitFor();
    assert.equal(await notice.getByText(noticeText, { exact: true }).count(), 0);
  }
);

test("#3017 the notice makes no requests on Setup and returns after leaving it", { timeout: 30000 }, async (t) => {
  const { open, noticeReads } = await fixture(t, { offline: true, controlledClock: true });
  const page = await open("setup");
  await page.getByText("Install", { exact: true }).waitFor({ state: "attached" });
  await page.clock.runFor(15000);
  assert.deepEqual(noticeReads, [], "Setup reads its own status");
  await page.getByRole("link", { name: "Continue to Library" }).click();
  await page.locator(".setup-notice").getByText(noticeText, { exact: true }).waitFor();
  assert.equal(noticeReads.length, 1);
  await page.locator(".setup-notice").getByRole("link", { name: "Open Setup" }).click();
  await page.waitForURL("**/next/setup");
  await page.clock.runFor(15000);
  assert.equal(noticeReads.length, 1, "opening Setup stops the notice's polling");
});

test("#3158 Setup shows persistence errors without losing installation status", { timeout: 60000 }, async (t) => {
  const { open, state } = await fixture(t);
  const page = await open("setup");
  await page.route("**/api/setup/stream", async (route) => {
    assert.equal(route.request().postDataJSON().persistResult, true);
    state.cliRuntimeReady = true;
    await route.fulfill({
      contentType: "application/x-ndjson",
      body:
        JSON.stringify({
          type: "complete",
          result: { status: "ok", persistenceError: "Could not save setup result." },
        }) + "\n",
    });
  });
  await page.getByRole("button", { name: "Run Setup", exact: true }).click();
  await page.getByRole("alert").filter({ hasText: "Could not save setup result." }).waitFor();
  await page.getByRole("status").filter({ hasText: "Setup complete." }).waitFor();
});

for (const [key, translated] of [
  ["setupBundleChanged", "The active app changed. Open Setup again."],
  ["bundleStateStale", "The app changed in another window — reload to continue."],
]) {
  test(`#3158 Setup translates persistence key ${key}`, { timeout: 60000 }, async (t) => {
    const { open, state } = await fixture(t);
    const page = await open("setup");
    await page.route("**/api/setup/stream", async (route) => {
      state.cliRuntimeReady = true;
      await route.fulfill({
        contentType: "application/x-ndjson",
        body: JSON.stringify({ type: "complete", result: { status: "ok", persistenceError: key } }) + "\n",
      });
    });
    await page.getByRole("button", { name: "Run Setup", exact: true }).click();
    await page.getByRole("alert").filter({ hasText: translated }).waitFor();
    await page.getByRole("status").filter({ hasText: "Setup complete." }).waitFor();
  });
}
