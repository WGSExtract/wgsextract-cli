import assert from "node:assert/strict";
import { availableParallelism } from "node:os";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;
const remoteDocumentCache = new Map();

async function openPage(t, options = {}) {
  const context = await sharedBrowser.newContext(options);
  let page;
  t.after(async () => {
    const errors = [];
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        errors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      errors.push(error);
    }
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new AggregateError(errors, "Remote sign-in page teardown failed");
  });
  page = await context.newPage();
  return page;
}

async function waitForApiResponse(page, url, pathname, trigger) {
  const origin = new URL(url).origin;
  const response = page.waitForResponse((candidate) => {
    const parsed = new URL(candidate.url());
    return parsed.origin === origin && parsed.pathname === pathname;
  });
  response.catch(() => {});
  await trigger();
  return await response;
}

async function pauseClockNow(page) {
  let leadMs = 250;
  while (true) {
    const target = (await page.evaluate(() => Date.now())) + leadMs;
    try {
      await page.clock.pauseAt(target);
      return target;
    } catch (error) {
      if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
      leadMs *= 2;
    }
  }
}

async function advanceClockForApiResponse(page, url, pathname, advanceMs, maxBudgetMs) {
  assert.ok(advanceMs <= maxBudgetMs, `Clock advance ${advanceMs}ms exceeds budget ${maxBudgetMs}ms for ${pathname}`);
  const origin = new URL(url).origin;
  const matches = (targetUrl) => {
    const parsed = new URL(targetUrl);
    return parsed.origin === origin && parsed.pathname === pathname;
  };
  let startedRequest;
  const requestWaiter = page.waitForRequest((request) => matches(request.url()));
  requestWaiter.catch(() => {});
  const baseTime = await page.evaluate(() => Date.now());
  const deadline = baseTime + maxBudgetMs;
  const pausedAt = await pauseClockNow(page);
  try {
    const remainingMs = Math.max(0, baseTime + advanceMs - pausedAt);
    if (remainingMs > 0) await page.clock.fastForward(remainingMs);
    startedRequest = await requestWaiter;
    const virtualNow = await page.evaluate(() => Date.now());
    assert.ok(
      virtualNow <= deadline,
      `Expected ${pathname} request to start by virtual time ${deadline}ms, got ${virtualNow}ms`
    );
  } finally {
    await page.clock.resume();
  }
  const response = await startedRequest.response();
  assert.ok(response, `Expected response for ${pathname}`);
  assert.equal(new URL(response.url()).origin, origin);
  assert.equal(new URL(response.url()).pathname, pathname);
  return response;
}

async function fetchRemoteDocument(route) {
  const response = await route.fetch();
  assert.equal(
    response.status(),
    200,
    `Expected HTTP 200 for remote document ${route.request().url()}, got ${response.status()}`
  );
  const html = (await response.text()).replace(
    '<meta name="gfc-api-token" content="">',
    '<meta name="gfc-api-token" content=""><meta name="wgse-remote-access" content="1">'
  );
  const headers = { ...response.headers() };
  delete headers["content-length"];
  return {
    status: response.status(),
    headers,
    body: html,
  };
}

async function routeRemoteDocuments(page, url, { cache = true } = {}) {
  await page.route(
    (reqUrl) => {
      if (reqUrl.origin !== url) return false;
      const p = reqUrl.pathname;
      return (
        p === "/sign-in" ||
        p === "/next" ||
        (p.startsWith("/next/") && !/^\/next\/(?:@|src\/|node_modules\/|assets\/)/.test(p))
      );
    },
    async (route) => {
      if (route.request().resourceType() !== "document") return route.continue();
      if (!cache) {
        await route.fulfill(await fetchRemoteDocument(route));
        return;
      }
      const { pathname, search } = new URL(route.request().url());
      const key = `${pathname}${search}`;
      let pending = remoteDocumentCache.get(key);
      if (!pending) {
        pending = fetchRemoteDocument(route).catch((error) => {
          remoteDocumentCache.delete(key);
          throw error;
        });
        remoteDocumentCache.set(key, pending);
      }
      await route.fulfill(await pending);
    }
  );
}

async function routeRemoteReadApis(page, { session, isSignedIn, libraryFileId }) {
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        path: "",
        target: "",
        values: { keep_awake: false },
        workspace: "",
        bundleWorkspace: "",
        hostName: "studio-mac",
        remote: true,
        remoteSession: session,
        ui: "next",
        network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
      },
    })
  );
  await page.route("**/api/next/library", (route) => {
    if (!isSignedIn()) return route.fulfill({ status: 401, json: { error: "unauthorized" } });
    return route.fulfill({
      json: {
        people: [
          {
            id: "alice",
            name: "Alice",
            files: [{ id: libraryFileId, name: "alice.vcf.gz", kind: "VCF", size_bytes: 2_000_000, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    });
  });
  await page.route("**/api/next/jobs*", (route) => {
    if (!isSignedIn()) return route.fulfill({ status: 401, json: { error: "unauthorized" } });
    return route.fulfill({ json: { jobs: [] } });
  });
}

async function routeDesktopSettingsPage(page) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-desktop-host-token";
  });
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
  await page.route("**/api/locales", (route) => route.fulfill({ json: { locales: [] } }));
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        path: "/tmp/config.toml",
        target: "/tmp/config.toml",
        displayPath: "~/wgs-extract/config.toml",
        values: { keep_awake: true },
        workspace: "/tmp/wgs-extract",
        bundleWorkspace: "/tmp/bundle",
        allowedRoots: [],
        hostName: "studio-mac",
        remote: false,
        ui: "next",
        network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
      },
    })
  );
  await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));
}

describe("remote-signin", { concurrency: SUITE_CONCURRENCY }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const previewPromise = startPreview(previewScope);
      const browserPromise = launchBrowser(browserScope);
      void previewPromise.catch(() => suiteAbort.abort());
      void browserPromise.catch(() => suiteAbort.abort());
      const [previewResult, browserResult] = await Promise.allSettled([previewPromise, browserPromise]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((result) => result.status === "rejected")
          .map((result) => result.reason);
        throw errors.length === 1 ? errors[0] : new AggregateError(errors, "Remote sign-in suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
      remoteDocumentCache.clear();
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    // Close browser before stopping preview so in-flight contexts settle cleanly.
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    remoteDocumentCache.clear();
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new AggregateError(errors, "Remote sign-in suite teardown failed");
  });

  test(
    "#2260: remote client signs in on a phone viewport, browses Library read-only, and signs out",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 390, height: 844 }, colorScheme: "light" });

      let signedIn = false;
      let attempts = 0;
      let failNextLogout = true;
      const session = {
        id: "a".repeat(32),
        device: "iPhone · Safari",
        createdAt: "2026-12-06T12:00:00.000Z",
        lastSeenAt: "2026-12-06T12:05:00.000Z",
        expiresAt: "2027-01-05T12:00:00.000Z",
      };
      const libraryFileId = "b".repeat(64);
      const filePostCalls = [];

      await routeRemoteDocuments(page, url);

      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({
          json: {
            enabled: true,
            authenticated: signedIn,
            remote: true,
            hostName: "studio-mac",
            ...(signedIn ? { session } : {}),
          },
        })
      );

      await page.route("**/api/remote-access/login", async (route) => {
        const body = route.request().postDataJSON();
        if (body?.password === "trigger-limit") {
          return route.fulfill({
            status: 429,
            headers: { "retry-after": "180" },
            json: { error: "Too many failed sign-in attempts.", code: "rate_limited", retryAfterSeconds: 180 },
          });
        }
        attempts += 1;
        if (body?.password !== "correct-horse-battery") {
          return route.fulfill({ status: 401, json: { error: "Incorrect password.", code: "invalid_password" } });
        }
        signedIn = true;
        return route.fulfill({ json: { authenticated: true, session } });
      });

      await page.route("**/api/remote-access/logout", (route) => {
        if (failNextLogout) {
          failNextLogout = false;
          return route.fulfill({ status: 500, json: { error: "Temporary error" } });
        }
        signedIn = false;
        return route.fulfill({ json: { ok: true } });
      });

      await routeRemoteReadApis(page, { session, isSignedIn: () => signedIn, libraryFileId });

      await page.route(`**/api/next/files/library/${libraryFileId}/download`, (route) => {
        if (route.request().method() === "POST") {
          filePostCalls.push(route.request().url());
          return route.fulfill({ json: { ok: true } });
        }
        return route.fulfill({
          status: 200,
          headers: {
            "content-type": "application/octet-stream",
            "content-disposition": 'attachment; filename="alice.vcf.gz"',
          },
          body: "vcf-data",
        });
      });

      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByText(/studio-mac/).waitFor();
      assert.equal(await page.locator('meta[name="gfc-api-token"]').getAttribute("content"), "");
      await assertMainFits(page);

      // Wrong password displays an alert.
      const passwordInput = page.getByLabel("Password");
      await passwordInput.fill("wrong-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("alert").getByText("Incorrect password. Try again.").waitFor();
      assert.equal(attempts, 1);

      // Rate-limited response displays wait guidance.
      await passwordInput.fill("trigger-limit");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page
        .getByRole("alert")
        .getByText(/Too many failed sign-in attempts.*3 min/)
        .waitFor();

      // Valid password signs in and opens the read-only Library on phone viewport.
      await passwordInput.fill("correct-horse-battery");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
      await page.getByRole("banner").getByRole("status").getByText("Connected to the app", { exact: true }).waitFor();
      await page.getByRole("link", { name: /Alice/ }).first().waitFor();
      await assertMainFits(page);

      // Remote session has no Add button and hides desktop-only navigation.
      assert.equal(await page.getByRole("link", { name: "Add files" }).count(), 0);
      await page.getByRole("button", { name: "Menu" }).click();
      const drawer = page.getByRole("dialog");
      await drawer.getByRole("button", { name: "Sign out", exact: true }).waitFor();
      assert.equal(await drawer.getByRole("link", { name: "Tasks" }).count(), 0);
      assert.equal(await drawer.getByRole("link", { name: "Genome viewer" }).count(), 0);
      assert.equal(await drawer.getByRole("button", { name: "Switch to classic" }).count(), 0);
      await drawer.getByRole("button", { name: "Close" }).click();

      // Open Alice's person page: files visible, path URL used (no '#'), no task runner sidebar, and single-column layout on wide viewports.
      await page.getByRole("link", { name: /Alice/ }).first().click();
      await page.getByRole("heading", { name: "Alice", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, `/next/people/alice-${slugFor("alice")}`);
      assert.equal(new URL(page.url()).hash, "");
      await page.getByRole("listitem").getByText("alice.vcf.gz").waitFor(); // locator-guard: dynamic — fixture filename
      await assertMainFits(page);
      await page.setViewportSize({ width: 1280, height: 900 });
      const wideLayout = await page.locator(".person-body").evaluate((el) => {
        const content = el.querySelector(".person-content");
        return {
          hasWithTasks: el.classList.contains("with-tasks"),
          columns: globalThis.getComputedStyle(el).gridTemplateColumns.trim().split(/\s+/).length,
          bodyWidth: el.getBoundingClientRect().width,
          contentWidth: content ? content.getBoundingClientRect().width : 0,
        };
      });
      assert.equal(wideLayout.hasWithTasks, false, "Remote person page must not reserve the task sidebar column");
      assert.equal(wideLayout.columns, 1, "Remote person page must stay single-column at >=950px container widths");
      assert.ok(
        Math.abs(wideLayout.bodyWidth - wideLayout.contentWidth) < 2,
        `Expected single-column content width (${wideLayout.contentWidth}) to match body (${wideLayout.bodyWidth})`
      );
      await page.setViewportSize({ width: 390, height: 844 });

      // Failed sign-out stays signed in and shows a retryable error; retrying signs out cleanly.
      await page.getByRole("button", { name: "Menu" }).click();
      const signOutDrawer = page.getByRole("dialog");
      await signOutDrawer.getByRole("button", { name: "Sign out", exact: true }).click();
      await signOutDrawer.getByRole("alert").getByText("Could not sign out. Try again.").waitFor();
      assert.equal(signedIn, true);
      assert.equal(await page.getByRole("heading", { name: "Sign in to WGS Extract" }).count(), 0);
      // #2907 E9: the original sign-out action becomes Retry, not a second identical action.
      assert.equal(await signOutDrawer.getByRole("button", { name: "Sign out", exact: true }).count(), 0);
      assert.equal(await signOutDrawer.getByRole("button", { name: "Try again", exact: true }).count(), 1);
      await signOutDrawer.getByRole("button", { name: "Try again", exact: true }).click();
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      assert.equal(signedIn, false);
    }
  );

  test(
    "#2260: revoked remote session returning 401 on settings, Library, or Jobs routes back to sign-in",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 390, height: 844 }, colorScheme: "light" });

      const session = {
        id: "c".repeat(32),
        device: "iPhone · Safari",
        createdAt: "2026-12-06T12:00:00.000Z",
        lastSeenAt: "2026-12-06T12:05:00.000Z",
        expiresAt: "2027-01-05T12:00:00.000Z",
      };

      await routeRemoteDocuments(page, url);

      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({ json: { enabled: true, authenticated: true, remote: true, hostName: "studio-mac", session } })
      );
      await page.route("**/api/remote-access/login", (route) =>
        route.fulfill({ json: { authenticated: true, session } })
      );

      // Case 1: /api/next/settings returns 401 with server error JSON (DesktopResponseError, not "HTTP 401").
      let settingsMode = "401";
      let libraryMode = "ok";
      let jobsMode = "ok";
      await page.route("**/api/next/settings", (route) => {
        if (settingsMode === "401") {
          return route.fulfill({ status: 401, json: { error: "Missing or invalid API token.", code: "unauthorized" } });
        }
        return route.fulfill({
          json: {
            path: "",
            target: "",
            values: { keep_awake: false },
            workspace: "",
            bundleWorkspace: "",
            hostName: "studio-mac",
            remote: true,
            remoteSession: session,
            ui: "next",
            network: { consent: "deferred", mode: "off", detectedCost: "unknown", allowUpdateChecks: false },
          },
        });
      });
      await page.route("**/api/next/library", (route) => {
        if (libraryMode === "401") {
          return route.fulfill({ status: 401, json: { error: "Missing or invalid API token.", code: "unauthorized" } });
        }
        return route.fulfill({ json: { people: [], unassigned: [] } });
      });
      await page.route("**/api/next/jobs*", (route) => {
        if (jobsMode === "401") {
          return route.fulfill({ status: 401, json: { error: "Missing or invalid API token.", code: "unauthorized" } });
        }
        return route.fulfill({ json: { jobs: [] } });
      });

      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByText("Your session ended. Sign in again to continue.").waitFor();

      // Case 2: sign in again, then a /api/next/library 401 routes back to sign-in.
      settingsMode = "ok";
      libraryMode = "401";
      await page.getByLabel("Password").fill("valid-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByText("Your session ended. Sign in again to continue.").waitFor();

      // Case 3: sign in again, then a subsequent /api/next/jobs 401 routes back to sign-in.
      libraryMode = "ok";
      jobsMode = "401";
      await page.getByLabel("Password").fill("valid-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByText("Your session ended. Sign in again to continue.").waitFor();
    }
  );

  test(
    "#2260: desktop Settings manages remote access enable, password change, sessions list, revoke, and disable",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 900 }, colorScheme: "light" });

      let enabled = false;
      let sessions = [];
      let remoteUrls = [];
      let failNextDisable = true;
      const configCalls = [];
      const revokeCalls = [];

      await routeDesktopSettingsPage(page);
      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({
          json: {
            enabled,
            hasPassword: enabled,
            remote: false,
            hostName: "studio-mac",
            sessions,
            remoteListening: enabled,
            remotePort: enabled ? 8788 : undefined,
            remoteUrls,
          },
        })
      );
      await page.route("**/api/remote-access/config", async (route) => {
        const body = route.request().postDataJSON();
        configCalls.push(body);
        if (body.action === "enable") {
          enabled = true;
          remoteUrls = [
            { url: "http://studio-mac.tail1234.ts.net:8788/", kind: "tailscale" },
            { url: "http://192.168.1.42:8788/", kind: "lan" },
          ];
          sessions = [
            {
              id: "a".repeat(32),
              device: "iPhone · Safari",
              createdAt: "2026-12-06T12:00:00.000Z",
              lastSeenAt: "2026-12-06T12:10:00.000Z",
              expiresAt: "2027-01-05T12:00:00.000Z",
            },
          ];
        } else if (body.action === "change_password") {
          sessions = [];
        } else if (body.action === "disable") {
          if (failNextDisable) {
            failNextDisable = false;
            return route.fulfill({ status: 500, json: { error: "Could not save config" } });
          }
          enabled = false;
          remoteUrls = [];
          sessions = [];
        }
        return route.fulfill({
          json: {
            enabled,
            hasPassword: enabled,
            sessions,
            remoteListening: enabled,
            remotePort: enabled ? 8788 : undefined,
            remoteUrls,
          },
        });
      });
      await page.route("**/api/remote-access/sessions/revoke", async (route) => {
        const body = route.request().postDataJSON();
        revokeCalls.push(body);
        sessions = body.all ? [] : sessions.filter((s) => s.id !== body.id);
        return route.fulfill({ json: { sessions } });
      });

      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const section = page.getByRole("region", { name: "Remote access" });
      const toggle = section.getByLabel(/Allow signing in from other devices/);
      await toggle.waitFor();
      assert.equal(await toggle.isChecked(), false);

      // Turning on asks for a password and validates mismatch before calling the server.
      await toggle.check();
      await section.getByLabel("Password", { exact: true }).fill("first-password-1");
      await section.getByLabel("Confirm password", { exact: true }).fill("different-password");
      await section.getByRole("button", { name: "Enable remote access" }).click();
      await section.getByRole("alert").getByText("The two passwords do not match.").waitFor();
      assert.equal(configCalls.length, 0);

      // Valid matching password enables remote access, shows remote URLs + HTTP/Tailscale warning, and active sessions.
      await section.getByLabel("Confirm password", { exact: true }).fill("first-password-1");
      await section.getByRole("button", { name: "Enable remote access" }).click();
      await section
        .getByRole("status")
        .getByText(/Remote access is on/)
        .waitFor();
      await section.getByText("http://studio-mac.tail1234.ts.net:8788/").waitFor(); // locator-guard: dynamic — runtime URL
      await section.getByText("http://192.168.1.42:8788/").waitFor(); // locator-guard: dynamic — runtime URL
      await section.getByText(/unencrypted HTTP.*Tailscale/i).waitFor();
      await section.getByText("iPhone · Safari").waitFor(); // locator-guard: dynamic — fixture metadata
      assert.equal(configCalls[0].action, "enable");

      // Revoking the session removes it from the list.
      await section.getByRole("button", { name: "Sign out iPhone · Safari" }).click(); // locator-guard: dynamic — composed fixture device and browser
      await section.getByText("No other devices are signed in.").waitFor();
      assert.deepEqual(revokeCalls, [{ id: "a".repeat(32) }]);

      // Changing password works and updates status.
      await section.getByRole("button", { name: "Change password" }).click();
      await section.getByLabel("New password", { exact: true }).fill("second-password-2");
      await section.getByLabel("Confirm password", { exact: true }).fill("second-password-2");
      await section.getByRole("button", { name: "Save password" }).click();
      await section
        .getByRole("status")
        .getByText(/Password updated/)
        .waitFor();
      assert.equal(configCalls[1].action, "change_password");

      // A failed disable restores the switch to checked and displays the error alert.
      await toggle.click();
      await section
        .getByRole("alert")
        .getByText(/Could not update remote access settings/)
        .waitFor();
      await toggle.and(page.locator(":enabled")).waitFor({ timeout: 5_000 });
      assert.equal(await toggle.isChecked(), true);
      assert.equal(configCalls[2].action, "disable");

      // Turning off again succeeds and disables remote access.
      await toggle.uncheck();
      await section
        .getByRole("status")
        .getByText(/Remote access is off/)
        .waitFor();
      await toggle.and(page.locator(":enabled")).waitFor({ timeout: 5_000 });
      assert.equal(await toggle.isChecked(), false);
      assert.equal(configCalls[3].action, "disable");
    }
  );

  test(
    "#2260: remote deep links preserve /next/<path> across sign-in and /sign-in?next= returns safely",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 390, height: 844 }, colorScheme: "light" });

      let signedIn = false;
      const session = {
        id: "d".repeat(32),
        device: "iPhone · Safari",
        createdAt: "2026-12-06T12:00:00.000Z",
        lastSeenAt: "2026-12-06T12:05:00.000Z",
        expiresAt: "2027-01-05T12:00:00.000Z",
      };
      const aliceCanonical = `/next/people/alice-${slugFor("alice")}`;

      await routeRemoteDocuments(page, url, { cache: false });

      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({
          json: {
            enabled: true,
            authenticated: signedIn,
            remote: true,
            hostName: "studio-mac",
            ...(signedIn ? { session } : {}),
          },
        })
      );
      await page.route("**/api/remote-access/login", (route) => {
        signedIn = true;
        return route.fulfill({ json: { authenticated: true, session } });
      });
      await routeRemoteReadApis(page, { session, isSignedIn: () => signedIn, libraryFileId: "f".repeat(64) });

      // 1. Unauthenticated visit to a /next/<path> deep link prompts for sign-in, then opens that exact page.
      await page.goto(`${url}/next/people/${slugFor("alice")}`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByLabel("Password").fill("valid-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Alice", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      await page.waitForURL((u) => u.pathname === aliceCanonical && u.hash === "");

      // 2. Signed-in reload on the deep link loads Alice's page directly.
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Alice", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, aliceCanonical);

      // 3. /sign-in?next=/next/<path> returns to the requested path after signing in.
      signedIn = false;
      await page.goto(`${url}/sign-in?next=${encodeURIComponent(`/next/people/${slugFor("alice")}`)}`, {
        waitUntil: "domcontentloaded",
      });
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByLabel("Password").fill("valid-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Alice", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      await page.waitForURL((u) => u.pathname === aliceCanonical && u.hash === "");

      // 4. Untrusted ?next= values fall back safely to /next/.
      signedIn = false;
      await page.goto(`${url}/sign-in?next=${encodeURIComponent("https://evil.example/next/people/alice")}`, {
        waitUntil: "domcontentloaded",
      });
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await page.getByLabel("Password").fill("valid-password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
      assert.equal(new URL(page.url()).origin, url);
      assert.equal(new URL(page.url()).pathname, "/next/");
    }
  );

  test("#2273: the remote sign-in page uses the browser's language before sign-in", { timeout: 60_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 390, height: 844 }, colorScheme: "light", locale: "de-DE" });
    await routeRemoteDocuments(page, url);
    await page.route("**/api/remote-access/status", (route) =>
      route.fulfill({ json: { enabled: true, authenticated: false, remote: true, hostName: "studio-mac" } })
    );
    await page.route("**/api/remote-access/login", (route) =>
      route.fulfill({ status: 401, json: { error: "Incorrect password.", code: "invalid_password" } })
    );

    await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { name: "Bei WGS Extract anmelden" }).waitFor(); // locator-guard: dynamic — translation under test
    assert.equal(await page.evaluate(() => document.documentElement.lang), "de");
    await page.getByLabel("Passwort").fill("wrong-password"); // locator-guard: dynamic — translation under test
    await page.getByRole("button", { name: "Anmelden", exact: true }).click(); // locator-guard: dynamic — translation under test
    await page.getByRole("alert").getByText("Falsches Passwort. Versuchen Sie es erneut.").waitFor(); // locator-guard: dynamic — translation under test
  });

  test(
    "#2273: desktop Settings refreshes signed-in devices while remote access is on and explains password and listener problems",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 900 }, colorScheme: "light" });
      await page.clock.install();
      await routeDesktopSettingsPage(page);

      let enabled = false;
      let remoteListening = false;
      let sessions = [];
      const configCalls = [];
      const statusJson = () => ({
        enabled,
        hasPassword: enabled,
        sessions,
        remoteListening,
        ...(remoteListening ? { remotePort: 8788 } : {}),
        remoteTLS: remoteListening,
        remoteUrls: remoteListening ? [{ url: "https://192.168.1.42:8788/", kind: "lan" }] : [],
      });
      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({ json: { ...statusJson(), remote: false, hostName: "studio-mac" } })
      );
      await page.route("**/api/remote-access/config", (route) => {
        const body = route.request().postDataJSON();
        configCalls.push(body);
        if (body.password === "invalid-tls-pair") {
          return route.fulfill({ status: 400, json: { error: "Invalid TLS pair", code: "remote_tls_invalid" } });
        }
        if (body.password === "server-rejects-length") {
          return route.fulfill({
            status: 400,
            json: { error: "Password must be at most 256 characters.", code: "password_too_long" },
          });
        }
        if (body.password === "rolled-back-off-pw") {
          enabled = false;
          remoteListening = false;
          return route.fulfill({
            status: 500,
            json: {
              error: "Could not update remote access, so it was turned off.",
              code: "remote_access_rolled_back_off",
            },
          });
        }
        if (body.password === "double-failure-pw") {
          // The rollback could not be written: config.toml still says on, but the listener is stopped.
          enabled = true;
          remoteListening = false;
          return route.fulfill({
            status: 500,
            json: { error: "Could not turn remote access off.", code: "remote_access_rollback_failed" },
          });
        }
        enabled = true;
        remoteListening = true;
        sessions = [];
        return route.fulfill({ json: statusJson() });
      });

      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const section = page.getByRole("region", { name: "Remote access" });
      const toggle = section.getByLabel(/Allow signing in from other devices/);
      await toggle.waitFor();
      await toggle.check();
      await section.getByText("Use 8 to 256 characters.", { exact: false }).waitFor(); // locator-guard: dynamic — interpolated password limits
      const passwordInput = section.getByLabel("Password", { exact: true });
      const confirmInput = section.getByLabel("Confirm password", { exact: true });
      assert.equal(await passwordInput.getAttribute("maxlength"), "256");
      assert.equal(await confirmInput.getAttribute("maxlength"), "256");

      // An over-long password set without typing is refused in the form with the limit, before any request.
      for (const input of [passwordInput, confirmInput]) {
        await input.evaluate((element) => {
          element.value = "x".repeat(300);
          element.dispatchEvent(new globalThis.Event("input", { bubbles: true }));
        });
      }
      await section.getByRole("button", { name: "Enable remote access" }).click();
      await section.getByRole("alert").getByText("Enter a password of at most 256 characters.").waitFor();
      assert.equal(configCalls.length, 0);

      // The server's length error keeps its guidance instead of the generic retry message.
      await passwordInput.fill("server-rejects-length");
      await confirmInput.fill("server-rejects-length");
      const lengthReject = await waitForApiResponse(page, url, "/api/remote-access/config", () =>
        section.getByRole("button", { name: "Enable remote access" }).click()
      );
      assert.equal(lengthReject.status(), 400);
      await section.getByRole("alert").getByText("Enter a password of at most 256 characters.").waitFor();
      assert.equal(configCalls.length, 1);

      await passwordInput.fill("invalid-tls-pair");
      await confirmInput.fill("invalid-tls-pair");
      await section.getByRole("button", { name: "Enable remote access" }).click();
      await section
        .getByRole("alert")
        .getByText(/Could not load the TLS certificate and key/)
        .waitFor();

      // Enabling shows no devices; a phone that signs in afterwards appears without reopening Settings.
      await passwordInput.fill("first-password-1");
      await confirmInput.fill("first-password-1");
      await section.getByRole("button", { name: "Enable remote access" }).click();
      await section.getByText("No other devices are signed in.").waitFor();
      await section.getByText("https://192.168.1.42:8788/").waitFor(); // locator-guard: dynamic — runtime URL
      await section.getByText("Remote connections use HTTPS (TLS).").waitFor();
      assert.equal(await section.getByText(/unencrypted HTTP/i).count(), 0);
      sessions = [
        {
          id: "e".repeat(32),
          device: "iPhone · Safari",
          createdAt: "2026-12-06T12:00:00.000Z",
          lastSeenAt: "2026-12-06T12:10:00.000Z",
          expiresAt: "2027-01-05T12:00:00.000Z",
        },
      ];
      const refreshed = await advanceClockForApiResponse(page, url, "/api/remote-access/status", 10_000, 11_000);
      assert.equal(refreshed.ok(), true);
      await section.getByRole("button", { name: "Sign out iPhone · Safari" }).waitFor(); // locator-guard: dynamic — composed fixture device and browser

      // A double failure leaves config.toml on with the listener stopped: Settings says so and asks to turn it off.
      await section.getByRole("button", { name: "Change password" }).click();
      await section.getByLabel("New password", { exact: true }).fill("double-failure-pw");
      await confirmInput.fill("double-failure-pw");
      await section.getByRole("button", { name: "Save password" }).click();
      await section
        .getByRole("alert")
        .getByText(
          "Could not update remote access or turn it off. config.toml still has remote access on with the password you just entered, and the app will accept that password the next time it starts. Turn remote access off."
        )
        .waitFor();
      assert.equal(await section.getByText(/Could not update remote access settings/).count(), 0);
      await section
        .getByRole("alert")
        .getByText(/Could not start the remote access listener/)
        .waitFor();
      await toggle.and(page.locator(":enabled")).waitFor({ timeout: 5_000 });
      assert.equal(await toggle.isChecked(), true);
      assert.equal(await section.getByText("http://192.168.1.42:8788/").count(), 0); // locator-guard: dynamic — runtime URL

      // When the rollback could only turn remote access off, Settings says it is off now. The form stays open after an error.
      await section.getByLabel("New password", { exact: true }).fill("rolled-back-off-pw");
      await confirmInput.fill("rolled-back-off-pw");
      await section.getByRole("button", { name: "Save password" }).click();
      await section
        .getByRole("alert")
        .getByText("Could not update remote access, so it was turned off. Turn it on again to use it.")
        .waitFor();
      // The alert appears before the recovery status read finishes; the toggle stays disabled until then.
      await toggle.and(page.locator(":enabled")).waitFor({ timeout: 5_000 });
      assert.equal(await toggle.isChecked(), false);
    }
  );

  test(
    "#2273: desktop Settings keeps a sign-out that couldn't be saved visible and retryable with no devices left",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 900 }, colorScheme: "light" });
      await routeDesktopSettingsPage(page);

      let sessions = [
        {
          id: "f".repeat(32),
          device: "iPad · Safari",
          createdAt: "2026-12-06T12:00:00.000Z",
          lastSeenAt: "2026-12-06T12:10:00.000Z",
          expiresAt: "2027-01-05T12:00:00.000Z",
        },
      ];
      let pendingRevocations = false;
      let failRevokes = 1;
      const revokeCalls = [];
      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({
          json: {
            enabled: true,
            hasPassword: true,
            remote: false,
            hostName: "studio-mac",
            sessions,
            pendingRevocations,
            remoteListening: true,
            remotePort: 8788,
            remoteUrls: [{ url: "http://192.168.1.42:8788/", kind: "lan" }],
          },
        })
      );
      await page.route("**/api/remote-access/sessions/revoke", (route) => {
        const body = route.request().postDataJSON();
        revokeCalls.push(body);
        // The server signs the device out in memory, but saving that fails: it stays pending.
        sessions = body.all ? [] : sessions.filter((s) => s.id !== body.id);
        if (failRevokes > 0) {
          failRevokes -= 1;
          pendingRevocations = true;
          return route.fulfill({ status: 500, json: { error: "EIO" } });
        }
        pendingRevocations = false;
        return route.fulfill({ json: { sessions, pendingRevocations } });
      });

      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const section = page.getByRole("region", { name: "Remote access" });
      await section.getByRole("button", { name: "Sign out iPad · Safari" }).click(); // locator-guard: dynamic — composed fixture device and browser
      await section
        .getByRole("alert")
        .getByText(/Could not update remote access settings/)
        .waitFor();
      const pendingWarning = section.getByRole("alert").getByText(/A sign-out made here could not be saved/);
      await pendingWarning.waitFor();
      await section.getByText("No other devices are signed in.").waitFor();

      // The live list is empty, but Sign out all devices stays available to retry the save.
      await section.getByRole("button", { name: "Sign out all devices" }).click();
      await section.getByRole("status").getByText("All signed-in devices have been signed out.").waitFor();
      assert.equal(await pendingWarning.count(), 0);
      assert.equal(await section.getByRole("button", { name: "Sign out all devices" }).count(), 0);
      assert.deepEqual(revokeCalls, [{ id: "f".repeat(32) }, { all: true }]);
    }
  );

  test(
    "#2377: desktop Settings warns when the signed-in devices file can't be read and offers Sign out all",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 900 }, colorScheme: "light" });
      await routeDesktopSettingsPage(page);

      // The server can't read its sessions file, so it lists no devices until Sign out all replaces it.
      let sessionsUnreadable = true;
      const revokeCalls = [];
      await page.route("**/api/remote-access/status", (route) =>
        route.fulfill({
          json: {
            enabled: true,
            hasPassword: true,
            remote: false,
            hostName: "studio-mac",
            sessions: [],
            pendingRevocations: false,
            sessionsUnreadable,
            remoteListening: true,
            remotePort: 8788,
            remoteUrls: [{ url: "http://192.168.1.42:8788/", kind: "lan" }],
          },
        })
      );
      await page.route("**/api/remote-access/sessions/revoke", (route) => {
        revokeCalls.push(route.request().postDataJSON());
        sessionsUnreadable = false;
        return route.fulfill({ json: { sessions: [], pendingRevocations: false, sessionsUnreadable } });
      });

      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const section = page.getByRole("region", { name: "Remote access" });
      const warning = section.getByRole("alert").getByText(/The list of signed-in devices can’t be read/);
      await warning.waitFor();
      assert.equal(await section.getByText("No other devices are signed in.").count(), 0);

      await section.getByRole("button", { name: "Sign out all devices" }).click();
      await section.getByRole("status").getByText("All signed-in devices have been signed out.").waitFor();
      assert.equal(await warning.count(), 0);
      await section.getByText("No other devices are signed in.").waitFor();
      assert.deepEqual(revokeCalls, [{ all: true }]);
    }
  );

  test(
    "#2648: Remote Access marks status unknown and offers Retry when recovery status read fails after an uncertain mutation",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1280, height: 900 }, colorScheme: "light" });
      await routeDesktopSettingsPage(page);

      let enabled = false;
      let failStatusReads = 0;
      await page.route("**/api/remote-access/status", (route) => {
        if (failStatusReads > 0) {
          failStatusReads -= 1;
          return route.fulfill({ status: 503, json: { error: "temporarily unavailable" } });
        }
        return route.fulfill({
          json: {
            enabled,
            hasPassword: enabled,
            remote: false,
            hostName: "studio-mac",
            sessions: [],
            remoteListening: enabled,
            ...(enabled ? { remotePort: 8788 } : {}),
            remoteUrls: enabled ? [{ url: "http://192.168.1.42:8788/", kind: "lan" }] : [],
          },
        });
      });
      await page.route("**/api/remote-access/config", (route) => {
        // Server actually enables remote access, but the reply is lost and the next status read fails too.
        enabled = true;
        failStatusReads = 1;
        return route.fulfill({ status: 503, json: { error: "response lost" } });
      });

      await page.goto(`${url}/next/settings`, { waitUntil: "domcontentloaded" });
      const section = page.getByRole("region", { name: "Remote access" });
      const toggle = section.getByLabel(/Allow signing in from other devices/);
      await toggle.waitFor();
      assert.equal(await toggle.isChecked(), false);

      await toggle.check();
      await section.getByLabel("Password", { exact: true }).fill("valid-password-1");
      await section.getByLabel("Confirm password", { exact: true }).fill("valid-password-1");
      await section.getByRole("button", { name: "Enable remote access" }).click();

      // Must not leave the stale unchecked switch visible; show unknown-status error and Retry.
      await section.getByRole("alert").getByText("Could not load remote access status.").waitFor();
      assert.equal(await toggle.count(), 0);
      const retryButton = section.getByRole("button", { name: "Try again" });
      await retryButton.waitFor();

      // Clicking Retry recovers the true server state (enabled = true).
      await retryButton.click();
      await toggle.waitFor();
      assert.equal(await toggle.isChecked(), true);
      await section.getByText("No other devices are signed in.").waitFor();
    }
  );

  test(
    "remote sign-in scrolls internally on short landscape viewports and centers on tall viewports",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 800, height: 240 }, colorScheme: "light" });

      let signedIn = false;
      const session = {
        id: "9".repeat(32),
        device: "Phone · Landscape",
        createdAt: "2026-12-06T12:00:00.000Z",
        lastSeenAt: "2026-12-06T12:05:00.000Z",
        expiresAt: "2027-01-05T12:00:00.000Z",
      };

      let releaseInitialStatus;
      const initialStatusGate = new Promise((resolve) => {
        releaseInitialStatus = resolve;
      });
      let firstStatus = true;

      await routeRemoteDocuments(page, url);
      await page.route("**/api/remote-access/status", async (route) => {
        if (firstStatus) {
          firstStatus = false;
          await initialStatusGate;
        }
        return route.fulfill({
          json: {
            enabled: true,
            authenticated: signedIn,
            remote: true,
            hostName: "studio-mac",
            ...(signedIn ? { session } : {}),
          },
        });
      });
      await page.route("**/api/remote-access/login", (route) => {
        signedIn = true;
        return route.fulfill({ json: { authenticated: true, session } });
      });
      await routeRemoteReadApis(page, { session, isSignedIn: () => signedIn, libraryFileId: "e".repeat(64) });

      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      await page.locator("main.remote-loading-shell").waitFor();

      const loadingMetrics = await page.evaluate(() => {
        const main = document.querySelector("main.remote-loading-shell");
        const firstChild = main?.firstElementChild ?? null;
        const mainStyle = main ? globalThis.getComputedStyle(main) : null;
        const mainRect = main?.getBoundingClientRect();
        const childRect = firstChild?.getBoundingClientRect();
        return {
          mainOverflowY: mainStyle?.overflowY ?? "",
          mainHeight: mainRect?.height ?? 0,
          mainTop: mainRect?.top ?? -1,
          childTop: childRect?.top ?? -1,
          viewportHeight: globalThis.innerHeight,
        };
      });
      assert.equal(loadingMetrics.mainOverflowY, "auto", "loading shell <main> must use overflow-y: auto");
      assert.ok(
        loadingMetrics.mainHeight > 0 && loadingMetrics.mainHeight <= loadingMetrics.viewportHeight + 1,
        `loading shell height should stay within viewport, got ${loadingMetrics.mainHeight} vs ${loadingMetrics.viewportHeight}`
      );
      assert.ok(
        loadingMetrics.childTop >= loadingMetrics.mainTop - 1,
        `loading shell content top must not be clipped (${loadingMetrics.childTop} < ${loadingMetrics.mainTop})`
      );

      releaseInitialStatus();
      await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
      await assertMainFits(page);

      const initialMetrics = await page.evaluate(() => {
        const main = document.querySelector("main.remote-signin-shell");
        const card = document.querySelector(".remote-signin-card");
        const button = document.querySelector("button.remote-signin-submit");
        const mainStyle = main ? globalThis.getComputedStyle(main) : null;
        const mainRect = main?.getBoundingClientRect();
        const cardRect = card?.getBoundingClientRect();
        const buttonRect = button?.getBoundingClientRect();
        return {
          windowScrollY: globalThis.scrollY,
          htmlScrollTop: document.documentElement.scrollTop,
          bodyScrollTop: document.body.scrollTop,
          mainOverflowY: mainStyle?.overflowY ?? "",
          mainClientHeight: main?.clientHeight ?? 0,
          mainScrollHeight: main?.scrollHeight ?? 0,
          mainScrollTop: main?.scrollTop ?? -1,
          mainTop: mainRect?.top ?? -1,
          mainBottom: mainRect?.bottom ?? -1,
          cardTop: cardRect?.top ?? -1,
          cardBottom: cardRect?.bottom ?? -1,
          buttonBottom: buttonRect?.bottom ?? -1,
        };
      });

      assert.equal(initialMetrics.windowScrollY, 0, "window.scrollY must stay 0");
      assert.equal(initialMetrics.htmlScrollTop, 0, "documentElement.scrollTop must stay 0");
      assert.equal(initialMetrics.bodyScrollTop, 0, "body.scrollTop must stay 0");
      assert.equal(initialMetrics.mainOverflowY, "auto", "remote sign-in <main> must use overflow-y: auto");
      assert.ok(
        initialMetrics.mainClientHeight > 0 && initialMetrics.mainClientHeight <= 240,
        `remote sign-in <main> clientHeight (${initialMetrics.mainClientHeight}) must fit within 240px viewport`
      );
      assert.ok(
        initialMetrics.mainScrollHeight > initialMetrics.mainClientHeight,
        `remote sign-in <main> must overflow vertically at 800x240 (scrollHeight=${initialMetrics.mainScrollHeight}, clientHeight=${initialMetrics.mainClientHeight})`
      );
      assert.equal(initialMetrics.mainScrollTop, 0, "remote sign-in <main> should start at scrollTop 0");
      assert.ok(
        initialMetrics.cardTop >= initialMetrics.mainTop - 1,
        `card top (${initialMetrics.cardTop}) must not be clipped above <main> (${initialMetrics.mainTop})`
      );
      assert.ok(
        initialMetrics.buttonBottom > initialMetrics.mainBottom,
        `submit button (${initialMetrics.buttonBottom}) should start below <main> bottom (${initialMetrics.mainBottom}) so scrolling is exercised`
      );

      // Verify the card remains vertically centered when the viewport is tall enough.
      await page.setViewportSize({ width: 800, height: 720 });
      const tallMetrics = await page.evaluate(() => {
        const main = document.querySelector("main.remote-signin-shell");
        const card = document.querySelector(".remote-signin-card");
        const mainRect = main?.getBoundingClientRect();
        const cardRect = card?.getBoundingClientRect();
        return {
          mainTop: mainRect?.top ?? 0,
          mainBottom: mainRect?.bottom ?? 0,
          cardTop: cardRect?.top ?? 0,
          cardBottom: cardRect?.bottom ?? 0,
        };
      });
      const topGap = tallMetrics.cardTop - tallMetrics.mainTop;
      const bottomGap = tallMetrics.mainBottom - tallMetrics.cardBottom;
      assert.ok(
        topGap > 20 && Math.abs(topGap - bottomGap) <= 2,
        `Expected card to be vertically centered on tall viewport (topGap=${topGap}, bottomGap=${bottomGap})`
      );

      // Return to short landscape, scroll the submit button into view inside <main>, and sign in cleanly.
      await page.setViewportSize({ width: 800, height: 240 });
      await page.getByLabel("Password").fill("valid-password");
      const submitButton = page.getByRole("button", { name: "Sign in", exact: true });
      await submitButton.scrollIntoViewIfNeeded();

      const scrolledMetrics = await page.evaluate(() => {
        const main = document.querySelector("main.remote-signin-shell");
        const button = document.querySelector("button.remote-signin-submit");
        const mainRect = main?.getBoundingClientRect();
        const buttonRect = button?.getBoundingClientRect();
        return {
          windowScrollY: globalThis.scrollY,
          htmlScrollTop: document.documentElement.scrollTop,
          bodyScrollTop: document.body.scrollTop,
          mainScrollTop: main?.scrollTop ?? 0,
          mainTop: mainRect?.top ?? -1,
          mainBottom: mainRect?.bottom ?? -1,
          buttonTop: buttonRect?.top ?? -1,
          buttonBottom: buttonRect?.bottom ?? -1,
        };
      });

      assert.equal(scrolledMetrics.windowScrollY, 0, "scrolling submit button must not scroll window");
      assert.equal(scrolledMetrics.htmlScrollTop, 0, "scrolling submit button must not scroll documentElement");
      assert.equal(scrolledMetrics.bodyScrollTop, 0, "scrolling submit button must not scroll body");
      assert.ok(scrolledMetrics.mainScrollTop > 0, "remote sign-in <main> must scroll internally to reveal submit");
      assert.ok(
        scrolledMetrics.buttonTop >= scrolledMetrics.mainTop - 1 &&
          scrolledMetrics.buttonBottom <= scrolledMetrics.mainBottom + 1,
        `submit button (${scrolledMetrics.buttonTop}..${scrolledMetrics.buttonBottom}) must be visible inside <main> (${scrolledMetrics.mainTop}..${scrolledMetrics.mainBottom})`
      );

      await submitButton.click();
      await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
      assert.equal(signedIn, true);
    }
  );
});
