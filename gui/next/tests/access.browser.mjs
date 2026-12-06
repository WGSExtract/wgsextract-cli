import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const output = fileURLToPath(new URL("../../../out/w4-viewer/", import.meta.url));

test(
  "Phone access shows no pairing controls and the demo viewer does not pretend to have local tracks",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    const remote = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) remote.push(request.url());
    });
    await page.goto(`${url}/next/#phone`);
    const phone = page.getByRole("link", { name: "Phone access" });
    await page.getByRole("heading", { name: "Phone access" }).waitFor();
    assert.equal(await phone.getAttribute("aria-current"), "page");
    await page.getByText("Not available yet").waitFor();
    await page.getByText(/no public port forwarding or cloud relay/).waitFor();
    assert.equal(await page.locator("main").getByRole("button").count(), 0);
    assert.equal(await page.getByRole("switch").count(), 0);

    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/phone-light.png`, animations: "disabled" });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.screenshot({ path: `${output}/phone-dark.png`, animations: "disabled" });
    await page.getByRole("link", { name: "Genome viewer" }).click();
    await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
    await page.getByText(/available in the installed app/).waitFor();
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
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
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
    await page.goto(`${url}/next/#person/local-person`);
    const button = page.getByRole("button", { name: "Open moved.cram in genome viewer" });
    await button.press("Enter");
    await page
      .getByRole("alert")
      .getByText(/was moved/)
      .waitFor();
    assert.equal(page.url(), `${url}/next/#person/local-person`);
    assert.equal(await page.locator("main iframe").count(), 0);
    const recovery = page.locator("main").getByRole("link", { name: "Add files" });
    assert.equal(await recovery.getAttribute("href"), "#add");
    await page.getByRole("button", { name: "Back to Local person" }).click();
    assert.equal(await button.evaluate((element) => element === document.activeElement), true);
    await page.getByRole("heading", { name: "Local person" }).waitFor();
  }
);

test(
  "#2064: an unindexed Library track opened from Genome viewer can open index repair",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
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
    await page.goto(`${url}/next/#viewer`);
    await page.getByRole("button", { name: "Open unindexed.bam in genome viewer" }).click();
    await page.getByRole("button", { name: "Review index repair" }).click();
    const dialog = page.getByRole("dialog", { name: "Review fix" });
    await dialog.getByRole("button", { name: /Review missing index/ }).waitFor();
    assert.equal(new URL(page.url()).hash, "#viewer");
  }
);

test("#2064: Viewer and person pages offer View for compressed VCFs only", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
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
  const conversion = { id: "saved-conversion", op: "bam/to-cram", status: "succeeded", created: "2026-01-01" };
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
  for (const route of ["viewer", "person/local-person"]) {
    await page.goto(`${url}/next/#${route}`);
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
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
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
    for (const [hash, name] of [
      ["#person/local-person", "Local person"],
      ["#viewer", "Genome viewer"],
    ]) {
      const location = `${url}/next/${hash}`;
      await page.goto(location);
      const opener = page.getByRole("button", { name: "Open reads.bam in genome viewer" });
      await opener.click();
      await page
        .getByRole("alert")
        .getByText(/was moved/)
        .waitFor();
      const sidebarLink = page
        .getByRole("navigation", { name: "WGS Extract" })
        .getByRole("link", { name, exact: true });
      if (hash === "#viewer") await sidebarLink.press("Enter");
      else await sidebarLink.click();
      await opener.waitFor();
      assert.equal(page.url(), location);
      assert.equal(await opener.evaluate((element) => element === document.activeElement), true);
    }
  }
);

function remoteSessionFixture() {
  return {
    id: "remote-session-1",
    locus: "chr20:1000-2000",
    files: {
      reference: {
        id: "remote",
        name: "hs38.fa.gz",
        fastaURL: "/viewer-remote-data/remote-session-1/ref",
        indexURL: "/viewer-remote-data/remote-session-1/fai",
        compressedIndexURL: "/viewer-remote-data/remote-session-1/gzi",
        headers: { "x-gfc-viewer-token": "file-only-grant" },
        wholeGenomeView: false,
      },
      tracks: [
        {
          name: "sample.cram",
          format: "cram",
          type: "alignment",
          indexed: true,
          url: "/viewer-remote-data/remote-session-1/track",
          indexURL: "/viewer-remote-data/remote-session-1/index",
          headers: { "x-gfc-viewer-token": "file-only-grant" },
        },
      ],
    },
  };
}

test(
  "#2196: Settings Network links in-app to #viewer and remote desktop sessions hide remote viewer controls",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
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

    await page.goto(`${url}/next/#settings/network`);
    const viewerLink = page.getByRole("link", { name: "Open genome viewer", exact: true });
    await viewerLink.waitFor();
    assert.equal(await viewerLink.getAttribute("href"), "#viewer");
    await viewerLink.click();
    assert.equal(page.url(), `${url}/next/#viewer`);
    await page.getByText("View files on a remote server", { exact: true }).waitFor();

    isRemoteClient = true;
    await page.reload();
    await page.getByText(/Open the genome viewer on the computer running the app/).waitFor();
    assert.equal(await page.getByText("View files on a remote server").count(), 0);
    await page.goto(`${url}/next/#settings/network`);
    await page.getByRole("heading", { name: "Network and privacy" }).waitFor();
    assert.equal(await page.getByRole("link", { name: "Open genome viewer" }).count(), 0);
    assert.deepEqual(outside, []);
  }
);

test(
  "#2196: #viewer remote server stays offline by default and blocks connects when Network mode is off",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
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

    await page.goto(`${url}/next/#viewer`);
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
    assert.equal(await settingsLink.getAttribute("href"), "#settings/network");
    const connectButton = page.getByRole("button", { name: "Connect and view remote file", exact: true });
    assert.equal(await connectButton.isDisabled(), true);

    // Also verify server-side 403 enforcement if Network mode changed after settings were read.
    networkMode = "full";
    await page.reload();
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
  "#2196: #viewer remote server enforces consent, plaintext warning, open, session revoke and forget",
  { timeout: 45_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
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

    await page.goto(`${url}/next/#viewer`);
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
    assert.equal(await page.getByText("Reads and calls stay on this computer.").count(), 0);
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
    await page.getByRole("button", { name: "Back to genome viewer", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector('iframe[src="/viewer/context"]'));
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
