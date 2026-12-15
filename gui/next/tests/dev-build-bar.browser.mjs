import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test(
  "dev build bar renders pinned yellow strip, ticks age live under fake clock, reserves bottom padding, and shows on remote sign-in",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(
      t,
      ["--mock-speed", "10"],
      {},
      { env: { WGSE_DEV_BUILD: "1", WGSE_BUILD_BRANCH: "topic/test-dev-bar" } }
    );
    const browser = await launchBrowser(t);
    const viewport = { width: 1280, height: 800 };

    const page = await browser.newPage({ viewport });
    await page.goto(`${url}/next/`);
    const bar = page.getByTestId("dev-build-bar");
    await bar.waitFor();

    const title = await bar.getAttribute("title");
    assert.ok(title, "Expected title tooltip with full SHA and ISO build timestamp");
    const titleMatch = title.match(/^topic\/test-dev-bar @ ([0-9a-f]{40}) \(([^)]+)\)$/);
    assert.ok(titleMatch, `Unexpected dev-build-bar tooltip: ${title}`);
    const [, fullSha, builtAtIso] = titleMatch;
    const builtAtMs = Date.parse(builtAtIso);
    assert.ok(Number.isFinite(builtAtMs), `Invalid ISO timestamp in tooltip: ${builtAtIso}`);

    const text = (await bar.textContent())?.trim() ?? "";
    assert.match(
      text,
      /^topic\/test-dev-bar - [0-9a-f]{7,} - \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: \S+)? - .+$/,
      `Unexpected dev build bar text: ${text}`
    );
    const shortSha = text.split(" - ")[1];
    assert.ok(fullSha.startsWith(shortSha), `Expected ${fullSha} to start with ${shortSha}`);

    const styles = await bar.evaluate((element) => {
      const barStyle = globalThis.getComputedStyle(element);
      const bodyStyle = globalThis.getComputedStyle(document.body);
      return {
        position: barStyle.position,
        height: barStyle.height,
        backgroundColor: barStyle.backgroundColor,
        color: barStyle.color,
        borderTopColor: barStyle.borderTopColor,
        bodyPaddingBottom: bodyStyle.paddingBottom,
      };
    });
    assert.equal(styles.position, "fixed");
    assert.equal(styles.height, "22px");
    assert.equal(styles.backgroundColor, "rgb(250, 204, 21)");
    assert.equal(styles.color, "rgb(28, 25, 23)");
    assert.equal(styles.borderTopColor, "rgb(202, 138, 4)");
    assert.equal(styles.bodyPaddingBottom, "22px");

    const barBox = await bar.boundingBox();
    const appBox = await page.locator(".app").boundingBox();
    assert.ok(barBox && appBox, "Expected bounding boxes for dev bar and .app");
    assert.equal(Math.round(barBox.height), 22);
    assert.equal(Math.round(barBox.y + barBox.height), viewport.height);
    assert.ok(
      appBox.y + appBox.height <= barBox.y + 0.5,
      `Expected .app bottom (${appBox.y + appBox.height}) not to overlap dev bar top (${barBox.y})`
    );
    await assertMainFits(page);
    await page.close();

    // Live age ticking under Playwright fake clock (pauseAt -> fastForward -> resume).
    const clockPage = await browser.newPage({ viewport });
    await clockPage.clock.pauseAt(new Date(builtAtMs + 10_000));
    await clockPage.goto(`${url}/next/`);
    const clockBar = clockPage.getByTestId("dev-build-bar");
    await clockBar.waitFor();
    assert.match((await clockBar.textContent())?.trim() ?? "", / - just now$/);

    await clockPage.clock.fastForward("04:00");
    await clockPage.waitForFunction(() => {
      const el = document.querySelector('[data-testid="dev-build-bar"]');
      return Boolean(el?.textContent?.trim().endsWith(" - 4m ago"));
    });

    await clockPage.clock.fastForward("02:15:00");
    await clockPage.waitForFunction(() => {
      const el = document.querySelector('[data-testid="dev-build-bar"]');
      return Boolean(el?.textContent?.trim().endsWith(" - 2h 19m ago"));
    });

    await clockPage.clock.resume();
    await clockPage.close();

    // Also renders on the RemoteSignIn screen without overlapping it.
    const remotePage = await browser.newPage({ viewport: { width: 390, height: 844 } });
    await remotePage.route(
      (reqUrl) => reqUrl.origin === url && (reqUrl.pathname === "/next/" || reqUrl.pathname === "/sign-in"),
      async (route) => {
        if (route.request().resourceType() !== "document") return route.continue();
        const response = await route.fetch();
        const html = (await response.text()).replace(
          '<meta name="gfc-api-token" content="">',
          '<meta name="gfc-api-token" content=""><meta name="wgse-remote-access" content="1">'
        );
        await route.fulfill({ response, body: html });
      }
    );
    await remotePage.route("**/api/remote-access/status", (route) =>
      route.fulfill({ json: { enabled: true, authenticated: false, hostName: "dev-host" } })
    );
    await remotePage.goto(`${url}/next/`);
    await remotePage.locator(".remote-signin-shell").waitFor();
    const remoteBar = remotePage.getByTestId("dev-build-bar");
    await remoteBar.waitFor();
    const remoteBarBox = await remoteBar.boundingBox();
    const signinBox = await remotePage.locator(".remote-signin-shell").boundingBox();
    assert.ok(remoteBarBox && signinBox);
    assert.ok(
      signinBox.y + signinBox.height <= remoteBarBox.y + 0.5,
      `Expected RemoteSignIn bottom (${signinBox.y + signinBox.height}) not to overlap dev bar top (${remoteBarBox.y})`
    );
    await remotePage.close();
  }
);

test(
  "Vite dev server mode renders dev build bar directly from vite.config.js define",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(
      t,
      ["--mock-speed", "10"],
      {},
      { dev: true, env: { WGSE_DEV_BUILD: "1", WGSE_BUILD_BRANCH: "topic/vite-dev-bar" } }
    );
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.goto(`${url}/next/`);
    const bar = page.getByTestId("dev-build-bar");
    await bar.waitFor();
    assert.match((await bar.textContent())?.trim() ?? "", /^topic\/vite-dev-bar - [0-9a-f]{7,} - /);
    await page.close();
  }
);

test("disabled mode (WGSE_DEV_BUILD=0) renders no bar and zero bottom padding", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const viewport = { width: 1280, height: 800 };
  const page = await browser.newPage({ viewport });
  await page.goto(`${url}/next/`);
  await page.getByRole("main").waitFor();

  assert.equal(await page.getByTestId("dev-build-bar").count(), 0);
  const bodyPaddingBottom = await page.evaluate(() => globalThis.getComputedStyle(document.body).paddingBottom);
  assert.equal(bodyPaddingBottom, "0px");
  const appBox = await page.locator(".app").boundingBox();
  assert.ok(appBox);
  assert.equal(Math.round(appBox.height), viewport.height);
  await page.close();
});
