import assert from "node:assert/strict";
import { availableParallelism } from "node:os";
import test, { after, before, describe } from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const SUITE_CONCURRENCY = Math.min(4, Math.max(2, availableParallelism()));

let sharedUrl;
let sharedBrowser;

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
    if (errors.length > 1) throw new AggregateError(errors, "Access page teardown failed");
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

describe("access", { concurrency: SUITE_CONCURRENCY }, () => {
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
        throw errors.length === 1 ? errors[0] : new AggregateError(errors, "Access suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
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
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new AggregateError(errors, "Access suite teardown failed");
  });

  test(
    "Phone access placeholder is removed from Sidebar and demo viewer does not pretend to have local tracks",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1440, height: 900 }, colorScheme: "light" });
      const remote = [];
      page.on("request", (request) => {
        if (!request.url().startsWith(`${url}/`)) remote.push(request.url());
      });
      await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
      assert.equal(await page.locator('a[href="/next/phone"]').count(), 0);
      await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
      await page.getByText(/available in the desktop app/).waitFor();
      assert.equal(await page.getByRole("link", { name: "Choose files manually" }).count(), 0);
      assert.equal(await page.getByText("View files on a remote server").count(), 0);
      assert.equal(await page.getByRole("heading", { name: "Library tracks" }).count(), 0);
      assert.deepEqual(remote, []);
    }
  );

  test(
    "#1992: a moved Library track can return focus to the same person or open Add without a file URL",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      const id = "a".repeat(64);
      const file = {
        id,
        name: "moved.cram",
        kind: "CRAM",
        location: "/allowed/moved.cram",
        size_bytes: 200,
        status: "ready",
      };
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({
          json: {
            version: "fixture",
            people: [{ id: "local-person", name: "Local person", files: [file] }],
            unassigned: [],
          },
        })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
      await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "trackMissing" } }));
      await page.goto(`${url}/next/people/${slugFor("local-person")}`, { waitUntil: "domcontentloaded" });
      const button = page.getByRole("button", { name: "Open moved.cram in genome viewer" });
      await button.press("Enter");
      await page
        .getByRole("alert")
        .getByText(/was moved/)
        .waitFor();
      assert.match(
        page.url(),
        new RegExp(`^${url.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}/next/people/local-person-[0-9a-z]{6}$`)
      );
      assert.equal(await page.locator("main iframe").count(), 0);
      const recovery = page.locator("main").getByRole("link", { name: "Add files" });
      assert.equal(await recovery.getAttribute("href"), "/next/add");
      await page.getByRole("button", { name: "Back to Local person" }).click();
      assert.equal(await button.evaluate((element) => element === document.activeElement), true);
      await page.getByRole("heading", { name: "Local person" }).waitFor();
    }
  );

  test(
    "#2064: an unindexed Library track opened from Genome viewer can open index repair",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      const file = {
        id: "b".repeat(64),
        name: "unindexed.bam",
        kind: "BAM",
        location: "/allowed/unindexed.bam",
        size_bytes: 200,
        status: "needs_fix",
        readiness: { index: "missing", coordinate_sorted: true },
      };
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({
          json: { version: "fixture", people: [], unassigned: [file] },
        })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
      await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "indexMissing" } }));
      await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
      await page.getByRole("button", { name: "Open unindexed.bam in genome viewer" }).click();
      await page.getByRole("button", { name: "Review index repair" }).click();
      const dialog = page.getByRole("dialog", { name: "Review fix" });
      await dialog.getByRole("button", { name: /Review missing index/ }).waitFor();
      assert.equal(new URL(page.url()).pathname, "/next/viewer");
    }
  );

  test(
    "#2368: the viewer asks for each online-only file it names and approves only those paths",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      const file = {
        id: "c".repeat(64),
        name: "cloud.bam",
        kind: "BAM",
        location: "/allowed/cloud.bam",
        size_bytes: 200,
        status: "online_only",
      };
      const index = "/refs/hg38.fa.fai";
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({ json: { version: "fixture", people: [], unassigned: [file] } })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
      const approvals = [];
      await page.route("**/api/viewer/open-context", (route) => {
        const approved = route.request().postDataJSON().approvedOnlineOnly;
        approvals.push(approved);
        return route.fulfill({
          json: approved.includes(index)
            ? { problem: "trackMissing" }
            : { problem: "trackOnlineOnly", fileName: "hg38.fa.fai", onlineOnlyPaths: [index] },
        });
      });
      await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
      await page.getByRole("button", { name: "Open cloud.bam in genome viewer" }).click();
      const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
      await dialog.getByText(/cloud\.bam/).waitFor();
      await dialog.getByRole("button", { name: "Download and continue" }).click();
      await page.locator("main").getByRole("button", { name: "Download and continue" }).click();
      await dialog.getByText(/hg38\.fa\.fai/).waitFor();
      await dialog.getByRole("button", { name: "Download and continue" }).click();
      await page
        .getByRole("alert")
        .getByText(/was moved/)
        .waitFor();
      assert.deepEqual(approvals, [[file.location], [file.location, index]]);
    }
  );

  test("#2064: Viewer and person pages offer View for compressed VCFs only", { timeout: 45_000 }, async (t) => {
    const url = sharedUrl;
    const page = await openPage(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-host";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" } } })
    );
    const compressed = ["calls.vcf.gz", "typed.g.vcf.bgz"];
    const plain = ["calls.vcf", "typed.g.vcf"];
    const files = [...compressed, ...plain].map((name, index) => ({
      id: String(index).repeat(64),
      name,
      kind: "VCF",
      location: `/allowed/${name}`,
      size_bytes: 200,
      status: "ready",
    }));
    const reads = {
      id: "a".repeat(64),
      name: "reads.bam",
      kind: "BAM",
      location: "/allowed/reads.bam",
      size_bytes: 200,
      status: "ready",
    };
    const conversion = {
      id: "saved-conversion",
      op: "reads/convert",
      recipe_selector: "cram",
      status: "succeeded",
      created: "2026-01-01",
    };
    const track = {
      id: "b".repeat(64),
      name: "converted.cram",
      kind: "CRAM",
      location: "/allowed/converted.cram",
      size_bytes: 100,
      status: "ready",
      job: conversion.id,
      person_sources_complete: true,
      source_ids: [reads.id],
    };
    await page.route(/\/v1\/library\?/, (route) =>
      route.fulfill({
        json: {
          version: "fixture",
          people: [{ id: "local-person", name: "Local person", files: [...files, reads, track] }],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/jobs?source=*", (route) =>
      route.fulfill({
        json: {
          jobs: new URL(route.request().url()).searchParams.get("source") === reads.location ? [conversion] : [],
        },
      })
    );
    await page.route(`**/v1/jobs/${conversion.id}`, (route) =>
      route.fulfill({
        json: {
          ...conversion,
          result: { outputs: [{ path: track.location }] },
        },
      })
    );
    for (const route of ["viewer", `people/${slugFor("local-person")}`]) {
      await page.goto(`${url}/next/${route}`, { waitUntil: "domcontentloaded" });
      for (const name of compressed) {
        await page.getByRole("button", { name: `Open ${name} in genome viewer`, exact: true }).waitFor();
      }
      for (const name of plain) {
        assert.equal(await page.getByRole("button", { name: `Open ${name} in genome viewer`, exact: true }).count(), 0);
      }
    }
    const row = page.getByRole("row").filter({ hasText: "CRAM conversion" });
    await row.getByRole("button", { name: "Open converted.cram in genome viewer" }).waitFor();
  });

  test(
    "#2064: activating the current sidebar link closes the viewer without changing the route",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      const file = {
        id: "c".repeat(64),
        name: "reads.bam",
        kind: "BAM",
        location: "/allowed/reads.bam",
        size_bytes: 200,
        status: "ready",
      };
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({
          json: {
            version: "fixture",
            people: [{ id: "local-person", name: "Local person", files: [file] }],
            unassigned: [],
          },
        })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
      await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "trackMissing" } }));
      for (const [routePath, name] of [
        [`/next/people/${slugFor("local-person")}`, "Local person"],
        ["/next/viewer", "Genome viewer"],
      ]) {
        const location = `${url}${routePath}`;
        await page.goto(location, { waitUntil: "domcontentloaded" });
        const opener = page.getByRole("button", { name: "Open reads.bam in genome viewer" });
        await opener.click();
        await page
          .getByRole("alert")
          .getByText(/was moved/)
          .waitFor();
        const sidebarLink = page
          .getByRole("navigation", { name: "WGS Extract" })
          .getByRole("link", { name, exact: true });
        const beforeClose = page.url();
        if (routePath === "/next/viewer") await sidebarLink.press("Enter");
        else await sidebarLink.click();
        await opener.waitFor();
        assert.equal(page.url(), beforeClose);
        assert.equal(await opener.evaluate((element) => element === document.activeElement), true);
      }
    }
  );

  function remoteSessionFixture(id = "remote-session-1") {
    return {
      id,
      locus: "chr20:1000-2000",
      files: {
        reference: {
          id: "remote",
          name: "hs38.fa.gz",
          fastaURL: `/viewer-remote-data/${id}/ref`,
          indexURL: `/viewer-remote-data/${id}/fai`,
          compressedIndexURL: `/viewer-remote-data/${id}/gzi`,
          headers: { "x-gfc-viewer-token": "file-only-grant" },
          wholeGenomeView: false,
        },
        tracks: [
          {
            name: "sample.cram",
            format: "cram",
            type: "alignment",
            indexed: true,
            url: `/viewer-remote-data/${id}/track`,
            indexURL: `/viewer-remote-data/${id}/index`,
            headers: { "x-gfc-viewer-token": "file-only-grant" },
          },
        ],
      },
    };
  }

  test(
    "#2196: Settings Network links in-app to /next/viewer and remote desktop sessions hide remote viewer controls",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1400, height: 900 } });
      const outside = [];
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      await page.route(
        (target) => target.origin !== new URL(url).origin,
        (route) => {
          outside.push(route.request().url());
          return route.abort();
        }
      );
      let isRemoteClient = false;
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            remote: isRemoteClient,
            ui: "next",
            workspace: "/fixture",
            bundleWorkspace: "/fixture/app",
            path: "/fixture/config.toml",
            target: "/fixture/config.toml",
            values: { keep_awake: false },
            network: { mode: "full", consent: "accepted", allowUpdateChecks: false, detectedCost: "unconstrained" },
          },
        })
      );
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({ json: { version: "fixture", people: [], unassigned: [] } })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));

      await page.goto(`${url}/next/settings/network`, { waitUntil: "domcontentloaded" });
      const viewerLink = page.getByRole("link", { name: "Open genome viewer", exact: true });
      await viewerLink.waitFor();
      assert.equal(await viewerLink.getAttribute("href"), "/next/viewer");
      await viewerLink.click();
      assert.equal(page.url(), `${url}/next/viewer`);
      await page.getByText("View files on a remote server", { exact: true }).waitFor();

      isRemoteClient = true;
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByText(/Open the genome viewer on the computer running the app/).waitFor();
      assert.equal(await page.getByText("View files on a remote server").count(), 0);
      await page.goto(`${url}/next/settings/network`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Network and privacy" }).waitFor();
      assert.equal(await page.getByRole("link", { name: "Open genome viewer" }).count(), 0);
      assert.deepEqual(outside, []);
    }
  );

  test(
    "#2196: /next/viewer remote server stays offline by default and blocks connects when Network mode is off",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1400, height: 900 } });
      const outside = [];
      const calls = [];
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      await page.route(
        (target) => target.origin !== new URL(url).origin,
        (route) => {
          outside.push(route.request().url());
          return route.abort();
        }
      );
      let networkMode = "off";
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            remote: false,
            ui: "next",
            network: { mode: networkMode, consent: "deferred", allowUpdateChecks: false, detectedCost: "unknown" },
          },
        })
      );
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({ json: { version: "fixture", people: [], unassigned: [] } })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: {} } }));
      await page.route("**/api/viewer/remote/*", (route) => {
        const action = route.request().url().split("/").at(-1);
        calls.push({ action, body: route.request().postDataJSON() });
        if (action === "status") {
          return route.fulfill({ json: { id: "conn-1", destination: "https://genomes.example/v1" } });
        }
        if (action === "open") {
          return route.fulfill({
            status: 403,
            json: { error: "This operation is not allowed by the Network mode setting." },
          });
        }
        return route.fulfill({ json: {} });
      });

      await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
      const summary = page.getByText("View files on a remote server", { exact: true });
      await summary.waitFor();
      assert.deepEqual(calls, []);

      await summary.click();
      await page.getByText("Destination: https://genomes.example/v1", { exact: true }).waitFor();
      assert.deepEqual(
        calls.map((call) => call.action),
        ["status"]
      );
      await page.getByText(/Remote viewing is turned off by your Network settings/).waitFor();
      const settingsLink = page.locator("details.remote-viewer").getByRole("link", { name: "Network settings" });
      assert.equal(await settingsLink.getAttribute("href"), "/next/settings/network");
      const connectButton = page.getByRole("button", { name: "Connect and view remote file", exact: true });
      assert.equal(await connectButton.isDisabled(), true);

      // Also verify server-side 403 enforcement if Network mode changed after settings were read.
      networkMode = "full";
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByText("View files on a remote server", { exact: true }).click();
      await page.locator('[name="remote-path"]').fill("/srv/sample.cram");
      await page.locator('[name="remote-index"]').fill("/srv/sample.cram.crai");
      await page.locator('[name="remote-reference"]').fill("/srv/hs38.fa.gz");
      await page.locator('[name="remote-locus"]').fill("chr20:1000-2000");
      await page.locator('[name="remote-consent"]').check();
      await page.getByRole("button", { name: "Connect and view remote file", exact: true }).click();
      await page
        .locator("details.remote-viewer")
        .getByRole("alert")
        .filter({ hasText: /Remote viewing is turned off by your Network settings/ })
        .waitFor();
      assert.equal(await page.locator("iframe").count(), 0);
      assert.deepEqual(outside, []);
    }
  );

  test(
    "#2196: /next/viewer remote server enforces consent, plaintext warning, open, session revoke and forget",
    { timeout: 45_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t, { viewport: { width: 1400, height: 900 } });
      const outside = [];
      const openCalls = [];
      const closeCalls = [];
      let forgetCalls = 0;
      let saved = {};
      let importIndex = 0;
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-host";
      });
      await page.route(
        (target) => target.origin !== new URL(url).origin,
        (route) => {
          outside.push(route.request().url());
          return route.abort();
        }
      );
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            remote: false,
            ui: "next",
            network: { mode: "full", consent: "accepted", allowUpdateChecks: false, detectedCost: "unconstrained" },
          },
        })
      );
      await page.route(/\/v1\/library\?/, (route) =>
        route.fulfill({ json: { version: "fixture", people: [], unassigned: [] } })
      );
      await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { viewerStrings: {} } } }));
      await page.route("**/viewer/context", (route) =>
        route.fulfill({
          contentType: "text/html",
          body: `<!doctype html><html><body><p id="ready">iframe</p><script>
          window.addEventListener("message", (event) => {
            if (event.data && event.data.type === "genomeViewerLabels") {
              document.getElementById("ready").textContent = event.data.session.id + ":" + event.data.session.files.reference.id;
            }
          });
          window.parent.postMessage({ type: "genomeViewerReady" }, location.origin);
        </script></body></html>`,
        })
      );
      await page.route("**/api/viewer/close", (route) => {
        closeCalls.push(route.request().postDataJSON());
        return route.fulfill({ json: { ok: true } });
      });
      await page.route("**/api/viewer/remote/*", (route) => {
        const action = route.request().url().split("/").at(-1);
        const body = route.request().postDataJSON();
        if (action === "status") return route.fulfill({ json: saved });
        if (action === "import") {
          importIndex++;
          if (importIndex === 1) {
            return route.fulfill({ status: 400, json: { error: "remoteConfigurationInvalid" } });
          }
          if (importIndex === 2) {
            saved = { id: "conn-http", destination: "http://10.0.0.8:8787/v1" };
            return route.fulfill({ json: saved });
          }
          saved = { id: "conn-https", destination: "https://genomes.example/v1" };
          return route.fulfill({ json: saved });
        }
        if (action === "forget") {
          forgetCalls++;
          saved = {};
          return route.fulfill({ json: {} });
        }
        if (action === "open") {
          openCalls.push(body);
          return route.fulfill({ json: remoteSessionFixture() });
        }
        return route.fulfill({ status: 404, json: {} });
      });

      await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
      await page.getByText("View files on a remote server", { exact: true }).click();
      await page.getByText("No remote server configured. Remote viewing is off.").waitFor();
      assert.equal(await page.getByRole("button", { name: "Forget server and revoke access" }).count(), 0);

      const chooseConfig = page.getByRole("button", { name: "Choose remote server config.toml", exact: true });
      await chooseConfig.click();
      await page
        .locator("details.remote-viewer")
        .getByRole("alert")
        .filter({ hasText: /Choose a regular config\.toml/ })
        .waitFor();

      await chooseConfig.click();
      await page.getByText("Destination: http://10.0.0.8:8787/v1", { exact: true }).waitFor();
      await page.getByText(/unencrypted HTTP/).waitFor();

      await chooseConfig.click();
      await page.getByText("Destination: https://genomes.example/v1", { exact: true }).waitFor();
      assert.equal(await page.getByText(/unencrypted HTTP/).count(), 0);

      const pathInput = page.locator('[name="remote-path"]');
      const indexInput = page.locator('[name="remote-index"]');
      const refInput = page.locator('[name="remote-reference"]');
      const locusInput = page.locator('[name="remote-locus"]');
      const consentBox = page.locator('[name="remote-consent"]');
      const connectButton = page.getByRole("button", { name: "Connect and view remote file", exact: true });

      await pathInput.fill("/srv/sample.cram");
      await indexInput.fill("/srv/sample.cram.crai");
      await refInput.fill("/srv/hs38.fa.gz");
      await locusInput.fill("chr20:1000-2000");

      // Submitting without consent must not contact /api/viewer/remote/open.
      await connectButton.click();
      assert.deepEqual(openCalls, []);

      // Editing any input clears prior transfer consent.
      await consentBox.check();
      assert.equal(await consentBox.isChecked(), true);
      await locusInput.fill("bad-locus");
      assert.equal(await consentBox.isChecked(), false);

      // Invalid locus is rejected locally before contacting /api/viewer/remote/open.
      await consentBox.check();
      await connectButton.click();
      await page
        .locator("details.remote-viewer")
        .getByRole("alert")
        .filter({ hasText: /chromosome:start-end/ })
        .waitFor();
      assert.deepEqual(openCalls, []);

      await locusInput.fill("chr20:1000-2000");
      assert.equal(await consentBox.isChecked(), false);
      await consentBox.check();
      await connectButton.click();

      await page
        .getByText("Reading selected byte ranges from https://genomes.example/v1. Closing this view revokes access.")
        .waitFor();
      await page.getByText("Remote reference", { exact: true }).waitFor();
      assert.equal(await page.getByText("Reads and calls stay on this computer.").count(), 0); // locator-guard: dynamic — removed copy must not return
      await page
        .frameLocator('iframe[src="/viewer/context"]')
        .locator("#ready")
        .filter({ hasText: "remote-session-1:remote" })
        .waitFor();
      assert.equal(openCalls.length, 1);
      assert.equal(openCalls[0].id, "conn-https");
      assert.equal(openCalls[0].path, "/srv/sample.cram");
      assert.equal(openCalls[0].index, "/srv/sample.cram.crai");
      assert.equal(openCalls[0].reference, "/srv/hs38.fa.gz");
      assert.equal(openCalls[0].locus, "chr20:1000-2000");
      assert.equal(openCalls[0].confirmed, true);
      assert.equal(typeof openCalls[0].requestID, "string");

      // Closing the viewer revokes the grant and requires fresh confirmation on return.
      const viewerClosed = await waitForApiResponse(page, url, "/api/viewer/close", async () => {
        await page.getByRole("button", { name: "Back to genome viewer", exact: true }).click();
        await page.waitForFunction(() => !document.querySelector('iframe[src="/viewer/context"]'));
      });
      assert.equal(viewerClosed.ok(), true);
      assert.deepEqual(closeCalls, [{ id: "remote-session-1" }]);
      assert.equal(await consentBox.isChecked(), false);

      // Forgetting the server revokes access and removes the remote file form.
      await page.getByRole("button", { name: "Forget server and revoke access", exact: true }).click();
      await page.getByText("No remote server configured. Remote viewing is off.").waitFor();
      assert.equal(forgetCalls, 1);
      assert.equal(await pathInput.count(), 0);
      assert.deepEqual(outside, []);
    }
  );

  async function openRemoteFixturePage(t, { track, onOpen, onClose }) {
    const url = sharedUrl;
    const page = await openPage(t, { viewport: { width: 1400, height: 900 } });
    const outside = [];
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-host";
    });
    await page.route(
      (target) => target.origin !== new URL(url).origin,
      (route) => {
        outside.push(route.request().url());
        return route.abort();
      }
    );
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote: false,
          ui: "next",
          network: { mode: "full", consent: "accepted", allowUpdateChecks: false, detectedCost: "unconstrained" },
        },
      })
    );
    await page.route(/\/v1\/library\?/, (route) =>
      route.fulfill({ json: { version: "fixture", people: [], unassigned: track ? [track] : [] } })
    );
    await page.route("**/api/manifest", (route) =>
      route.fulfill({ json: { labels: { viewerStrings: { open: "Open local files" } } } })
    );
    await page.route("**/api/viewer/open-context", (route) => route.fulfill({ json: { problem: "trackMissing" } }));
    await page.route("**/viewer/context", (route) =>
      route.fulfill({
        contentType: "text/html",
        body: `<!doctype html><html><body><p id="ready">iframe</p><script>
        window.addEventListener("message", (event) => {
          if (event.data && event.data.type === "genomeViewerLabels") {
            document.getElementById("ready").textContent = event.data.session.id;
          }
        });
        window.parent.postMessage({ type: "genomeViewerReady" }, location.origin);
      </script></body></html>`,
      })
    );
    await page.route("**/api/viewer/close", (route) => {
      onClose(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });
    await page.route("**/api/viewer/remote/*", (route) => {
      const action = route.request().url().split("/").at(-1);
      if (action === "status") {
        return route.fulfill({ json: { id: "conn-https", destination: "https://genomes.example/v1" } });
      }
      if (action === "open") return onOpen(route);
      return route.fulfill({ json: {} });
    });
    await page.goto(`${url}/next/viewer`, { waitUntil: "domcontentloaded" });
    return { page, outside };
  }

  async function fillRemoteForm(page) {
    await page.getByText("View files on a remote server", { exact: true }).click();
    await page.getByText("Destination: https://genomes.example/v1", { exact: true }).waitFor();
    await page.locator('[name="remote-path"]').fill("/srv/sample.cram");
    await page.locator('[name="remote-index"]').fill("/srv/sample.cram.crai");
    await page.locator('[name="remote-reference"]').fill("/srv/hs38.fa.gz");
    await page.locator('[name="remote-locus"]').fill("chr20:1000-2000");
    await page.locator('[name="remote-consent"]').check();
  }

  test(
    "#3031: a remote server can be chosen while the saved one is still being checked",
    { timeout: 45_000 },
    async (t) => {
      const { page } = await openRemoteFixturePage(t, { onClose: () => {} });
      const held = Promise.withResolvers();
      t.after(() => held.resolve());
      const checking = Promise.withResolvers();
      const answered = Promise.withResolvers();
      await page.route("**/api/viewer/remote/status", async (route) => {
        checking.resolve();
        await held.promise;
        await route.fulfill({ json: { id: "conn-old", destination: "https://old.example/v1" } }).catch(() => undefined);
        answered.resolve();
      });
      await page.route("**/api/viewer/remote/import", (route) =>
        route.fulfill({ json: { id: "conn-new", destination: "https://new.example/v1" } })
      );
      await page.getByText("View files on a remote server", { exact: true }).click();
      await checking.promise;
      const choose = page.getByRole("button", { name: "Choose remote server config.toml", exact: true });
      assert.equal(await choose.isEnabled(), true, "the status check must not swallow a click on Choose");
      await choose.click();
      const destination = page.getByText("Destination: https://new.example/v1", { exact: true });
      await destination.waitFor();

      // The check started before the import, so its late answer is out of date.
      held.resolve();
      await answered.promise;
      await page.evaluate(() => new Promise((resolve) => globalThis.setTimeout(resolve, 0)));
      assert.equal(await destination.isVisible(), true, "a late status answer must not replace the chosen server");
      assert.equal(await page.locator('[name="remote-path"]').isEnabled(), true);
    }
  );

  test(
    "#3031: a late status answer keeps the error of a configuration chosen meanwhile",
    { timeout: 45_000 },
    async (t) => {
      const { page } = await openRemoteFixturePage(t, { onClose: () => {} });
      const held = Promise.withResolvers();
      t.after(() => held.resolve());
      const checking = Promise.withResolvers();
      await page.route("**/api/viewer/remote/status", async (route) => {
        checking.resolve();
        await held.promise;
        await route.fulfill({ json: { id: "conn-saved", destination: "https://saved.example/v1" } });
      });
      await page.route("**/api/viewer/remote/import", (route) =>
        route.fulfill({ status: 400, json: { error: "remoteConfigurationInvalid" } })
      );
      await page.getByText("View files on a remote server", { exact: true }).click();
      await checking.promise;
      await page.getByRole("button", { name: "Choose remote server config.toml", exact: true }).click();
      const failure = page.locator("details.remote-viewer").getByRole("alert");
      await failure.waitFor();
      const message = await failure.textContent();
      held.resolve();
      await page.getByText("Destination: https://saved.example/v1", { exact: true }).waitFor();
      assert.deepEqual(await failure.allTextContents(), [message]);
    }
  );

  test(
    "#2196: pending remote open disables competing viewer controls and revokes a rejected remote session",
    { timeout: 45_000 },
    async (t) => {
      const closeCalls = [];
      let releaseOpen;
      t.after(() => releaseOpen?.());
      let notifyOpenStarted;
      let notifySessionClosed;
      const openStarted = new Promise((resolve) => {
        notifyOpenStarted = resolve;
      });
      const sessionClosed = new Promise((resolve) => {
        notifySessionClosed = resolve;
      });
      const track = {
        id: "d".repeat(64),
        name: "reads.bam",
        kind: "BAM",
        location: "/allowed/reads.bam",
        size_bytes: 200,
        status: "ready",
      };
      const { page, outside } = await openRemoteFixturePage(t, {
        track,
        onOpen: async (route) => {
          notifyOpenStarted();
          await new Promise((resolve) => {
            releaseOpen = resolve;
          });
          await route.fulfill({ json: remoteSessionFixture("remote-rejected-1") });
        },
        onClose: (payload) => {
          closeCalls.push(payload);
          if (payload?.id === "remote-rejected-1") notifySessionClosed();
        },
      });

      await page.getByText("Choose files manually", { exact: true }).click();
      const manualSubmit = page.locator("details.manual-files").getByRole("button", { name: "Open local files" });
      const trackButton = page.getByRole("button", { name: "Open reads.bam in genome viewer" });
      await manualSubmit.waitFor();
      assert.equal(await manualSubmit.isDisabled(), false);
      assert.equal(await trackButton.isDisabled(), false);

      await fillRemoteForm(page);
      await page.getByRole("button", { name: "Connect and view remote file", exact: true }).click();
      await openStarted;
      await page.getByText("Checking the remote files and opening the viewer…").waitFor();

      // Competing viewer launch controls on /next/viewer must be disabled while remote open is pending.
      assert.equal(await trackButton.isDisabled(), true);
      assert.equal(await manualSubmit.isDisabled(), true);

      // Defense in depth: if another viewer opens before the remote request resolves,
      // App.svelte rejects the second open and RemoteViewer revokes the dropped remote session.
      await trackButton.evaluate((element) => {
        element.disabled = false;
        element.click();
      });
      await page
        .getByRole("alert")
        .getByText(/was moved/)
        .waitFor();
      releaseOpen();
      await sessionClosed;

      assert.deepEqual(closeCalls, [{ id: "remote-rejected-1" }]);
      assert.equal(await page.locator('iframe[src="/viewer/context"]').count(), 0);

      await page.getByRole("button", { name: "Back to genome viewer", exact: true }).click();
      await trackButton.waitFor();
      assert.equal(await trackButton.isDisabled(), false);
      assert.equal(await manualSubmit.isDisabled(), false);
      assert.deepEqual(outside, []);
    }
  );

  test(
    "#2196: persisted pageshow after pagehide resets remote viewer state, clears consent and ignores stale callbacks",
    { timeout: 45_000 },
    async (t) => {
      const closeCalls = [];
      const openCalls = [];
      let staleRequestID = "";
      let notifyOwnerClosed;
      let notifyStaleClosed;
      const ownerClosed = new Promise((resolve) => {
        notifyOwnerClosed = resolve;
      });
      const staleClosed = new Promise((resolve) => {
        notifyStaleClosed = resolve;
      });
      const track = {
        id: "e".repeat(64),
        name: "reads.bam",
        kind: "BAM",
        location: "/allowed/reads.bam",
        size_bytes: 200,
        status: "ready",
      };
      const { page, outside } = await openRemoteFixturePage(t, {
        track,
        onOpen: (route) => {
          openCalls.push(route.request().postDataJSON());
          return route.fulfill({ json: remoteSessionFixture("remote-fresh-2") });
        },
        onClose: (payload) => {
          closeCalls.push(payload);
          if (staleRequestID && payload?.id === staleRequestID) notifyOwnerClosed();
          if (payload?.id === "remote-stale-1") notifyStaleClosed();
        },
      });

      const trackButton = page.getByRole("button", { name: "Open reads.bam in genome viewer" });
      const consentBox = page.locator('[name="remote-consent"]');
      const connectButton = page.getByRole("button", { name: "Connect and view remote file", exact: true });
      await fillRemoteForm(page);

      // Intercept the first /api/viewer/remote/open fetch in-page so we can settle it
      // AFTER a persisted pagehide -> pageshow cycle to prove stale callbacks are ignored and revoked.
      await page.evaluate((staleSession) => {
        const originalFetch = globalThis.fetch.bind(globalThis);
        let intercepted = false;
        globalThis.__wgseStaleOpen = { started: false, requestID: "", resolve: () => {} };
        globalThis.fetch = (input, init) => {
          const target = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          if (!intercepted && target.includes("/api/viewer/remote/open")) {
            intercepted = true;
            const body = typeof init?.body === "string" ? JSON.parse(init.body) : {};
            globalThis.__wgseStaleOpen.started = true;
            globalThis.__wgseStaleOpen.requestID = body.requestID ?? "";
            return new Promise((resolve) => {
              globalThis.__wgseStaleOpen.resolve = () =>
                resolve(
                  new globalThis.Response(JSON.stringify(staleSession), {
                    status: 200,
                    headers: { "content-type": "application/json" },
                  })
                );
            });
          }
          return originalFetch(input, init);
        };
      }, remoteSessionFixture("remote-stale-1"));

      await connectButton.click();
      await page.waitForFunction(() => globalThis.__wgseStaleOpen?.started === true);
      await page.getByText("Checking the remote files and opening the viewer…").waitFor();
      assert.equal(await connectButton.isDisabled(), true);
      assert.equal(await trackButton.isDisabled(), true);

      staleRequestID = await page.evaluate(() => globalThis.__wgseStaleOpen.requestID);
      assert.ok(staleRequestID);

      // Simulate bfcache hide and restore.
      await page.evaluate(() => {
        globalThis.dispatchEvent(new globalThis.PageTransitionEvent("pagehide", { persisted: true }));
      });
      await ownerClosed;
      await page.evaluate(() => {
        globalThis.dispatchEvent(new globalThis.PageTransitionEvent("pageshow", { persisted: true }));
      });

      // Persisted pageshow must re-enable controls, clear connecting/consent, and restore active lifecycle.
      assert.equal(await connectButton.isDisabled(), false);
      assert.equal(await trackButton.isDisabled(), false);
      assert.equal(await consentBox.isChecked(), false);
      assert.equal(await page.getByText("Checking the remote files and opening the viewer…").count(), 0);

      // Settle the pre-pagehide request after restore: it must not open the viewer and must revoke its session.
      await page.evaluate(() => globalThis.__wgseStaleOpen.resolve());
      await staleClosed;
      assert.equal(await page.locator('iframe[src="/viewer/context"]').count(), 0);
      assert.equal(
        closeCalls.some((call) => call?.id === staleRequestID),
        true
      );
      assert.equal(
        closeCalls.some((call) => call?.id === "remote-stale-1"),
        true
      );

      // Fresh submission after bfcache restore must require fresh consent and then succeed.
      await connectButton.click();
      assert.deepEqual(openCalls, []);

      await consentBox.check();
      await connectButton.click();
      await page
        .frameLocator('iframe[src="/viewer/context"]')
        .locator("#ready")
        .filter({ hasText: "remote-fresh-2" })
        .waitFor();
      assert.equal(openCalls.length, 1);
      assert.deepEqual(outside, []);
    }
  );

  test(
    "#2235: lost, truncated or unreadable remote open responses close the request owner while preserving handed-off sessions",
    { timeout: 45_000 },
    async (t) => {
      const closeCalls = [];
      const liveGrants = new Map();
      const opened = [];
      const openWaiters = new Map();
      const closeWaiters = new Map();
      let attempt = 0;

      function waitForOpen(index) {
        if (opened[index]) return Promise.resolve(opened[index]);
        return new Promise((resolve) => {
          openWaiters.set(index, resolve);
        });
      }

      function waitForClose(id) {
        if (closeCalls.some((call) => call?.id === id)) return Promise.resolve();
        return new Promise((resolve) => {
          closeWaiters.set(id, resolve);
        });
      }

      const { page, outside } = await openRemoteFixturePage(t, {
        onOpen: (route) => {
          const index = attempt;
          attempt += 1;
          const body = route.request().postDataJSON();
          const requestID = body.requestID;
          assert.equal(typeof requestID, "string");
          assert.ok(requestID.length > 0);
          opened.push(requestID);
          const sessionID = `remote-attempt-${attempt}`;
          // Simulate the backend creating a live grant owned by requestID before sending the response.
          liveGrants.set(sessionID, requestID);
          const waiter = openWaiters.get(index);
          if (waiter) {
            openWaiters.delete(index);
            waiter(requestID);
          }
          if (attempt === 1) return route.abort("connectionreset");
          if (attempt === 2) {
            return route.fulfill({
              status: 200,
              contentType: "application/json",
              body: `{"id":"${sessionID}","locus":`,
            });
          }
          return route.fulfill({ json: remoteSessionFixture(sessionID) });
        },
        onClose: (payload) => {
          closeCalls.push(payload);
          const id = payload?.id;
          for (const [grantID, owner] of liveGrants) {
            if (grantID === id || owner === id) liveGrants.delete(grantID);
          }
          const waiter = closeWaiters.get(id);
          if (waiter) {
            closeWaiters.delete(id);
            waiter();
          }
        },
      });

      const connectButton = page.getByRole("button", { name: "Connect and view remote file", exact: true });
      const remoteAlert = page.locator("details.remote-viewer").getByRole("alert");
      await fillRemoteForm(page);

      // 1. Network abort after server created the grant must close the request owner.
      await connectButton.click();
      const abortedRequestID = await waitForOpen(0);
      await waitForClose(abortedRequestID);
      await remoteAlert.waitFor();
      assert.equal(liveGrants.size, 0);
      assert.equal(await page.locator('iframe[src="/viewer/context"]').count(), 0);
      assert.equal(await connectButton.isDisabled(), false);

      // 2. Truncated JSON response after server created the grant must close the request owner.
      await connectButton.click();
      const truncatedRequestID = await waitForOpen(1);
      await waitForClose(truncatedRequestID);
      await remoteAlert.waitFor();
      assert.equal(liveGrants.size, 0);
      assert.equal(await page.locator('iframe[src="/viewer/context"]').count(), 0);
      assert.equal(await connectButton.isDisabled(), false);

      // 3. Body-read failure after 200 headers arrive must close the request owner.
      await page.evaluate(() => {
        const originalFetch = globalThis.fetch.bind(globalThis);
        let intercepted = false;
        globalThis.__wgseBodyReadError = { requestID: "" };
        globalThis.fetch = (input, init) => {
          const target = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          if (!intercepted && target.includes("/api/viewer/remote/open")) {
            intercepted = true;
            const body = typeof init?.body === "string" ? JSON.parse(init.body) : {};
            globalThis.__wgseBodyReadError.requestID = body.requestID ?? "";
            return Promise.resolve(
              new globalThis.Response(
                new globalThis.ReadableStream({
                  start(controller) {
                    controller.error(new TypeError("Truncated response body"));
                  },
                }),
                { status: 200, headers: { "content-type": "application/json" } }
              )
            );
          }
          return originalFetch(input, init);
        };
      });
      await connectButton.click();
      await page.waitForFunction(() => Boolean(globalThis.__wgseBodyReadError?.requestID));
      const bodyReadRequestID = await page.evaluate(() => globalThis.__wgseBodyReadError.requestID);
      assert.ok(bodyReadRequestID);
      await waitForClose(bodyReadRequestID);
      await remoteAlert.waitFor();
      assert.equal(await page.locator('iframe[src="/viewer/context"]').count(), 0);
      assert.equal(await connectButton.isDisabled(), false);

      // 4. Subsequent successful open hands off to ViewerView without closing the grant until ViewerView closes.
      await connectButton.click();
      const okRequestID = await waitForOpen(2);
      await page
        .frameLocator('iframe[src="/viewer/context"]')
        .locator("#ready")
        .filter({ hasText: "remote-attempt-3" })
        .waitFor();
      assert.equal(liveGrants.has("remote-attempt-3"), true);
      assert.equal(
        closeCalls.some((call) => call?.id === okRequestID || call?.id === "remote-attempt-3"),
        false
      );

      await page.getByRole("button", { name: "Back to genome viewer", exact: true }).click();
      await page.waitForFunction(() => !document.querySelector('iframe[src="/viewer/context"]'));
      await waitForClose("remote-attempt-3");
      assert.equal(liveGrants.size, 0);
      assert.deepEqual(outside, []);
    }
  );
});
