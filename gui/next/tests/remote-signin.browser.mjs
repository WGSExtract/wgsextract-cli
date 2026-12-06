import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test(
  "#2260: remote client signs in on a phone viewport, browses Library read-only, and signs out",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, colorScheme: "light" });

    let signedIn = false;
    let attempts = 0;
    const session = {
      id: "a".repeat(32),
      device: "iPhone · Safari",
      createdAt: "2026-12-06T12:00:00.000Z",
      lastSeenAt: "2026-12-06T12:05:00.000Z",
      expiresAt: "2027-01-05T12:00:00.000Z",
    };
    const libraryFileId = "b".repeat(64);
    const filePostCalls = [];

    await page.route(`${url}/next/`, async (route) => {
      const response = await route.fetch();
      const html = (await response.text()).replace(
        '<meta name="gfc-api-token" content="">',
        '<meta name="gfc-api-token" content=""><meta name="wgse-remote-access" content="1">'
      );
      await route.fulfill({ response, body: html });
    });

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
      signedIn = false;
      return route.fulfill({ json: { ok: true } });
    });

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
      if (!signedIn) return route.fulfill({ status: 401, json: { error: "unauthorized" } });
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
      if (!signedIn) return route.fulfill({ status: 401, json: { error: "unauthorized" } });
      return route.fulfill({ json: { jobs: [] } });
    });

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

    await page.goto(`${url}/next/`);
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
    await page.getByRole("link", { name: /Alice/ }).first().waitFor();
    await assertMainFits(page);

    // Remote session has no Add button and hides desktop-only navigation.
    assert.equal(await page.getByRole("link", { name: "Add files" }).count(), 0);
    await page.getByRole("button", { name: "Menu" }).click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("button", { name: "Sign out", exact: true }).waitFor();
    assert.equal(await drawer.getByRole("link", { name: "All tools" }).count(), 0);
    assert.equal(await drawer.getByRole("link", { name: "Genome viewer" }).count(), 0);
    assert.equal(await drawer.getByRole("button", { name: "Switch to classic" }).count(), 0);
    await drawer.getByRole("button", { name: "Close" }).click();

    // Open Alice's person page: files visible, no task runner sidebar.
    await page.getByRole("link", { name: /Alice/ }).first().click();
    await page.getByRole("heading", { name: "Alice", exact: true }).waitFor();
    await page.getByText("alice.vcf.gz").waitFor();
    await assertMainFits(page);

    // Sign out returns to the Sign-in page.
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Sign out", exact: true }).click();
    await page.getByRole("heading", { name: "Sign in to WGS Extract" }).waitFor();
    assert.equal(signedIn, false);
  }
);

test(
  "#2260: desktop Settings manages remote access enable, password change, sessions list, revoke, and disable",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-desktop-host-token";
    });

    let enabled = false;
    let sessions = [];
    const configCalls = [];
    const revokeCalls = [];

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
    await page.route("**/api/remote-access/status", (route) =>
      route.fulfill({
        json: { enabled, hasPassword: enabled, remote: false, hostName: "studio-mac", sessions },
      })
    );
    await page.route("**/api/remote-access/config", async (route) => {
      const body = route.request().postDataJSON();
      configCalls.push(body);
      if (body.action === "enable") {
        enabled = true;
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
        enabled = false;
        sessions = [];
      }
      return route.fulfill({ json: { enabled, hasPassword: enabled, sessions } });
    });
    await page.route("**/api/remote-access/sessions/revoke", async (route) => {
      const body = route.request().postDataJSON();
      revokeCalls.push(body);
      sessions = body.all ? [] : sessions.filter((s) => s.id !== body.id);
      return route.fulfill({ json: { sessions } });
    });
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs*", (route) => route.fulfill({ json: { jobs: [] } }));

    await page.goto(`${url}/next/#settings`);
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

    // Valid matching password enables remote access and shows active sessions.
    await section.getByLabel("Confirm password", { exact: true }).fill("first-password-1");
    await section.getByRole("button", { name: "Enable remote access" }).click();
    await section
      .getByRole("status")
      .getByText(/Remote access is on/)
      .waitFor();
    await section.getByText("iPhone · Safari").waitFor();
    assert.equal(configCalls[0].action, "enable");

    // Revoking the session removes it from the list.
    await section.getByRole("button", { name: "Sign out iPhone · Safari" }).click();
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

    // Turning off disables remote access.
    await toggle.uncheck();
    await section
      .getByRole("status")
      .getByText(/Remote access is off/)
      .waitFor();
    assert.equal(configCalls[2].action, "disable");
  }
);
