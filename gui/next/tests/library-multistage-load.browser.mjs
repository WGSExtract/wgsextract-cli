import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { choosePersonAction } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";

const aliceId = "a".repeat(32);
const bobId = "b".repeat(32);
const aliceFileId = "1".repeat(64);
const bobFileId = "2".repeat(64);

function makePerson(id, name, fileId, fileName, note = "") {
  return {
    id,
    name,
    ...(note ? { note } : {}),
    files: [
      {
        id: fileId,
        name: fileName,
        kind: "CRAM",
        size_bytes: 1_500_000_000,
        status: "ready",
        build: "GRCh38",
        location: `/data/${name}/${fileName}`,
        origin: "lab",
      },
    ],
  };
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

test(
  "#2738: Stage 1 paints immediately from X-WGSE-Library-Stale and Stage 2 updates smoothly in place without blanking",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    const stage2Gate = deferred();
    const stage2Started = deferred();
    const libraryRequests = [];

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) =>
      route.fulfill({
        json: {
          disks: [
            {
              id: "d".repeat(64),
              name: "Genomes",
              free_bytes: 42e9,
              reserved_bytes: 0,
              known_reserved_bytes: 0,
            },
          ],
        },
      })
    );
    await page.route("**/v1/library?include_unlisted=1", async (route) => {
      const reqUrl = new URL(route.request().url());
      const staleHeader = route.request().headers()["x-wgse-library-stale-ok"] ?? null;
      libraryRequests.push({ url: reqUrl.pathname + reqUrl.search, staleHeader });
      if (staleHeader === "1") {
        await route.fulfill({
          status: 200,
          headers: {
            "content-type": "application/json",
            "X-WGSE-Library-Stale": "1",
          },
          body: JSON.stringify({
            version: "v1-stage1",
            people: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram")],
            unassigned: [],
            unlisted: [],
            truncated: false,
          }),
        });
        return;
      }
      stage2Started.resolve();
      await stage2Gate.promise;
      await route.fulfill({
        status: 200,
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          version: "v2-stage2",
          people: [
            makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram"),
            makePerson(bobId, "Bob Babbage", bobFileId, "bob.cram"),
          ],
          unassigned: [],
          unlisted: [],
          truncated: false,
        }),
      });
    });

    await page.goto(`${url}/next/`);

    // Stage 1 renders Alice immediately while Stage 2 is still in flight — never blanked to Loading library…
    const libraryTable = page.getByRole("table", { name: "Library", exact: true });
    await libraryTable.getByRole("link", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await stage2Started.promise;
    assert.equal(await page.getByText("Loading library…").count(), 0);
    await page.getByRole("status").filter({ hasText: "Refreshing..." }).waitFor();
    assert.equal(await libraryTable.getByRole("link", { name: "Bob Babbage", exact: true }).count(), 0); // locator-guard: dynamic — fixture person name

    // Release Stage 2: Bob appears smoothly in place and Refreshing... clears without ever showing Loading library…
    stage2Gate.resolve();
    await libraryTable.getByRole("link", { name: "Bob Babbage", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await page.getByRole("status").filter({ hasText: "Refreshing..." }).waitFor({ state: "hidden" });
    assert.equal(await page.getByText("Loading library…").count(), 0);
    assert.deepEqual(libraryRequests, [
      { url: "/v1/library?include_unlisted=1", staleHeader: "1" },
      { url: "/v1/library?include_unlisted=1", staleHeader: null },
    ]);
  }
);

test(
  "#2738: refreshing an already-loaded Person page stays visible and never blanks back to StateLoading",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    const refreshGate = deferred();
    const refreshStarted = deferred();
    let libraryCalls = 0;

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/library/**", (route) =>
      route.fulfill({
        status: 409,
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ error: { code: "library_changed", message: "Library changed." } }),
      })
    );
    await page.route("**/v1/library*", async (route) => {
      libraryCalls += 1;
      if (libraryCalls === 1) {
        await route.fulfill({
          status: 200,
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            version: "v1-initial",
            people: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram", "Initial note")],
            unassigned: [],
            unlisted: [],
            truncated: false,
          }),
        });
        return;
      }
      refreshStarted.resolve();
      await refreshGate.promise;
      await route.fulfill({
        status: 200,
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          version: "v2-refreshed",
          people: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram", "Updated note")],
          unassigned: [],
          unlisted: [],
          truncated: false,
        }),
      });
    });

    await page.goto(`${url}/next/people/${slugFor(aliceId)}`);
    await page.getByRole("heading", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // Trigger edit -> 409 library_changed -> click "Refresh library" (invokes App.svelte refreshLibrary()).
    await choosePersonAction(page, "Edit name and details…");
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Note").fill("Edited note");
    await dialog.getByRole("button", { name: "Done", exact: true }).click();
    await dialog.getByRole("button", { name: "Refresh library", exact: true }).click();

    // While refresh is in flight, Person page stays rendered (never blanks to Loading library…) and shows Refreshing...
    await refreshStarted.promise;
    await page.getByRole("heading", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    assert.equal(await page.getByText("Loading library…").count(), 0);
    await page.getByRole("status").filter({ hasText: "Refreshing..." }).waitFor();

    // Complete refresh: updated note appears smoothly in place and Refreshing... clears.
    refreshGate.resolve();
    await page.getByText("Updated note", { exact: true }).waitFor(); // locator-guard: dynamic — fixture note
    await page.getByRole("status").filter({ hasText: "Refreshing..." }).waitFor({ state: "hidden" });
    assert.equal(await page.getByText("Loading library…").count(), 0);
  }
);

test(
  "#2738: failed non-destructive refresh keeps displayed Library visible and surfaces Try again notice",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    let stage2Attempts = 0;

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/library?include_unlisted=1", async (route) => {
      if (route.request().headers()["x-wgse-library-stale-ok"] === "1") {
        await route.fulfill({
          status: 200,
          headers: {
            "content-type": "application/json",
            "X-WGSE-Library-Stale": "1",
          },
          body: JSON.stringify({
            version: "v1-stale",
            people: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram")],
            unassigned: [],
            unlisted: [],
            truncated: false,
          }),
        });
        return;
      }
      stage2Attempts += 1;
      if (stage2Attempts === 1) {
        await route.fulfill({ status: 500, body: JSON.stringify({ error: { code: "internal", message: "boom" } }) });
        return;
      }
      await route.fulfill({
        status: 200,
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          version: "v2-recovered",
          people: [
            makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram"),
            makePerson(bobId, "Bob Babbage", bobFileId, "bob.cram"),
          ],
          unassigned: [],
          unlisted: [],
          truncated: false,
        }),
      });
    });

    await page.goto(`${url}/next/`);
    const libraryTable = page.getByRole("table", { name: "Library", exact: true });
    await libraryTable.getByRole("link", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // Stage 2 failed -> Alice stays visible (non-destructive) and a Retry alert is surfaced!
    const refreshAlert = page.getByRole("alert").filter({ hasText: "Couldn’t load the library." });
    await refreshAlert.waitFor();
    assert.equal(await page.getByText("Loading library…").count(), 0);
    await libraryTable.getByRole("link", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // Clicking Try again recovers in place and clears the alert without blanking!
    await refreshAlert.getByRole("button", { name: "Try again", exact: true }).click();
    await libraryTable.getByRole("link", { name: "Bob Babbage", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
    await refreshAlert.waitFor({ state: "hidden" });
    assert.equal(await page.getByText("Loading library…").count(), 0);
  }
);

test(
  "#2738: failed post-edit refresh preserves edit feedback and Undo alongside the separate refresh error alert",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });

    let getCount = 0;

    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route(`**/v1/library/files/${aliceFileId}/visibility`, (route) =>
      route.fulfill({ status: 200, json: { version: "v2-unlisted" } })
    );
    await page.route("**/v1/library*", async (route) => {
      getCount += 1;
      if (getCount === 1) {
        await route.fulfill({
          status: 200,
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            version: "v1-initial",
            people: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram")],
            unassigned: [],
            unlisted: [],
            truncated: false,
          }),
        });
        return;
      }
      if (getCount === 2) {
        // Post-edit refresh fails with 500 while edit itself succeeded!
        await route.fulfill({ status: 500, body: JSON.stringify({ error: { code: "internal", message: "boom" } }) });
        return;
      }
      await route.fulfill({
        status: 200,
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          version: "v2-unlisted",
          people: [{ id: aliceId, name: "Alice Lovelace", files: [] }],
          unassigned: [],
          unlisted: [makePerson(aliceId, "Alice Lovelace", aliceFileId, "alice.cram").files[0]],
          truncated: false,
        }),
      });
    });

    await page.goto(`${url}/next/people/${slugFor(aliceId)}`);
    await page.getByRole("heading", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

    // Unlist alice.cram -> POST visibility succeeds, post-edit GET /v1/library returns 500.
    await page.getByLabel("Actions for alice.cram").click(); // locator-guard: dynamic — fixture filename
    await page.getByRole("button", { name: /^Remove alice\.cram from Genome/ }).click(); // locator-guard: dynamic — fixture filename
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: "Remove from Genome", exact: true }).click();

    // BOTH the edit receipt + Undo button AND the separate refresh-error alert MUST stay visible!
    const editStatus = page.getByRole("status").filter({ hasText: "Removed from Genome. The file stays on disk." });
    await editStatus.waitFor();
    await page.getByRole("button", { name: "Undo", exact: true }).waitFor();
    const refreshAlert = page.getByRole("alert").filter({ hasText: "Couldn’t load the library." });
    await refreshAlert.waitFor();

    // Clicking Try again clears the refresh alert while keeping the Person page rendered.
    await refreshAlert.getByRole("button", { name: "Try again", exact: true }).click();
    await refreshAlert.waitFor({ state: "hidden" });
    await page.getByRole("heading", { name: "Alice Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
  }
);
