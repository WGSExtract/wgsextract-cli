import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personHash = "0652636882e74a1b9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb07";
const fileHash = "9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb070652636882e74a1b";
const jobUuid = "550e8400-e29b-41d4-a716-446655440000";

function makeLibrary(personName = "Minoo Bassari") {
  return {
    version: "rev-1",
    people: [
      {
        id: personHash,
        name: personName,
        files: [
          {
            id: fileHash,
            name: "Minoo_30x.cram",
            location: "/data/Minoo_30x.cram",
            kind: "CRAM",
            build: "GRCh38",
            ref: "hs38",
            size_bytes: 16_000_000,
            status: "ready",
            readiness: { coordinate_sorted: true, index: "present", catalog_reference: "installed" },
          },
        ],
      },
    ],
    unassigned: [],
    unlisted: [],
  };
}

function makeJob() {
  return {
    id: jobUuid,
    op: "info/coverage-sample",
    status: "succeeded",
    created: "2026-12-06T10:00:00Z",
    started: "2026-12-06T10:00:01Z",
    finished: "2026-12-06T10:00:05Z",
    params: { input: "/data/Minoo_30x.cram" },
    result: { status: "succeeded", metrics: { mean_depth: 30.4 }, outputs: [] },
  };
}

async function setupInstalledFixtures(page, { getPersonName, stateSaves }) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "routing-test-token";
  });
  let savedLinkNames = true;
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        path: "/workspace/config.toml",
        target: "/workspace/config.toml",
        values: { keep_awake: false },
        workspace: "/workspace",
        bundleWorkspace: "/bundle",
        bundleGeneration: 1,
        ui: "next",
        useNamesInLinks: savedLinkNames,
        network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
      },
    })
  );
  await page.route("**/api/state/save", (route) => {
    const body = route.request().postDataJSON();
    stateSaves.push(body);
    if (typeof body?.state?.useNamesInLinks === "boolean") savedLinkNames = body.state.useNamesInLinks;
    return route.fulfill({ json: { useNamesInLinks: savedLinkNames } });
  });
  await page.route("**/api/next/tools", (route) =>
    route.fulfill({ json: { tools: [], summary: { found: 0, total: 0 } } })
  );
  await page.route("**/api/next/references", (route) =>
    route.fulfill({
      json: {
        library: "/workspace/ref",
        genomes: [],
        catalog: [],
        managedResources: {},
        resourceRemovalAllowed: false,
      },
    })
  );
  await page.route("**/v1/library*", (route) => route.fulfill({ json: makeLibrary(getPersonName()) }));
  await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
  const job = makeJob();
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
  await page.route(`**/api/next/jobs/${jobUuid}*`, (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith("/outputs")) return route.fulfill({ json: { files: [] } });
    if (pathname.endsWith("/coverage")) return route.fulfill({ json: { status: "unavailable" } });
    return route.fulfill({ json: job });
  });
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
}

test(
  "#2190: path routing supports navigation, deep reloads, back/forward, rename stability and privacy switch",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    page.setDefaultTimeout(12_000);
    let personName = "Minoo Bassari";
    const stateSaves = [];
    await setupInstalledFixtures(page, { getPersonName: () => personName, stateSaves });

    // 1. Navigate from Library -> Person -> Ancestry -> Tool -> Job with readable slugs (no # or 64-char hashes).
    await page.goto(`${url}/next/`);
    const nav = page.getByRole("navigation", { name: "WGS Extract" });
    const personLink = nav.getByRole("link", { name: "Minoo Bassari", exact: true });
    await personLink.waitFor();
    const initialHref = await personLink.getAttribute("href");
    assert.match(initialHref, /^\/next\/people\/minoo-bassari-[0-9a-z]{6}$/);
    const suffix = initialHref.slice(initialHref.lastIndexOf("-") + 1);
    assert.equal(initialHref.includes(personHash), false);

    await personLink.click();
    await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, initialHref);
    assert.equal(new URL(page.url()).hash, "");

    const ancestryLink = page.getByRole("link", { name: "Ancestry and lineage", exact: true });
    const ancestryHref = await ancestryLink.getAttribute("href");
    assert.match(ancestryHref, new RegExp(`^/next/ancestry/minoo-bassari-${suffix}/minoo-30x-cram-[0-9a-z]{6}$`));
    assert.equal(ancestryHref.includes(fileHash), false);
    await ancestryLink.click();
    await page.getByRole("heading", { level: 1, name: "Ancestry and lineage for Minoo Bassari" }).waitFor();
    assert.equal(new URL(page.url()).pathname, ancestryHref);

    // 2. Reload on a deep path (/next/ancestry/<person>/<file>) and verify it renders cleanly.
    await page.reload();
    await page.getByRole("heading", { level: 1, name: "Ancestry and lineage for Minoo Bassari" }).waitFor();
    assert.equal(new URL(page.url()).pathname, ancestryHref);

    // 3. Browser Back and Forward work across History API entries.
    await page.goBack();
    await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, initialHref);

    await page.goBack();
    await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, "/next/");

    await page.goForward();
    await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, initialHref);

    // 4. Short job ID routing & reload on /next/jobs/<8-hex>.
    await nav.getByRole("link", { name: /^Jobs/ }).click();
    await page.getByRole("heading", { level: 1, name: "Jobs", exact: true }).waitFor();
    const jobLink = page
      .getByRole("main")
      .getByRole("link", { name: /coverage|View/i })
      .first();
    await jobLink.waitFor();
    assert.equal(await jobLink.getAttribute("href"), `/next/jobs/${jobUuid.slice(0, 8)}`);
    await jobLink.click();
    await page.waitForURL(new RegExp(`/next/jobs/${jobUuid.slice(0, 8)}$`));
    assert.equal(page.url().includes(jobUuid), false);
    await page.reload();
    assert.equal(new URL(page.url()).pathname, `/next/jobs/${jobUuid.slice(0, 8)}`);
    await page.getByRole("heading", { level: 1 }).waitFor();

    // 5. Slug rename stability: old slug resolves by suffix after person is renamed and canonicalizes URL.
    personName = "Minoo K. Bassari";
    await page.goto(`${url}${initialHref}`);
    await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor();
    await page.waitForFunction(
      (expected) => globalThis.location.pathname === expected,
      `/next/people/minoo-k-bassari-${suffix}`
    );
    await page.reload();
    await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, `/next/people/minoo-k-bassari-${suffix}`);

    // 6. Privacy switch "Use names in links" hides person/file names in links and persists.
    await nav.getByRole("link", { name: "Settings", exact: true }).click();
    await page.getByRole("heading", { level: 1, name: "Settings", exact: true }).waitFor();
    const toggle = page.getByRole("checkbox", { name: /Use names in links/ });
    assert.equal(await toggle.isChecked(), true);
    await toggle.uncheck();
    assert.equal(
      stateSaves.some((entry) => entry?.state?.useNamesInLinks === false),
      true
    );

    const opaquePersonLink = nav.getByRole("link", { name: "Minoo K. Bassari", exact: true });
    assert.equal(await opaquePersonLink.getAttribute("href"), `/next/people/${suffix}`);
    await opaquePersonLink.click();
    await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, `/next/people/${suffix}`);
    assert.equal(page.url().toLowerCase().includes("minoo"), false);

    const opaqueAncestryHref = await page
      .getByRole("link", { name: "Ancestry and lineage", exact: true })
      .getAttribute("href");
    assert.match(opaqueAncestryHref, new RegExp(`^/next/ancestry/${suffix}/[0-9a-z]{6}$`));
    assert.equal(opaqueAncestryHref.toLowerCase().includes("minoo"), false);

    // Reloading with privacy mode off still resolves the person and keeps the opaque URL.
    await page.reload();
    await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, `/next/people/${suffix}`);

    // Turning "Use names in links" back on restores readable name slugs.
    await nav.getByRole("link", { name: "Settings", exact: true }).click();
    await page.getByRole("checkbox", { name: /Use names in links/ }).check();
    assert.equal(
      await nav.getByRole("link", { name: "Minoo K. Bassari", exact: true }).getAttribute("href"),
      `/next/people/minoo-k-bassari-${suffix}`
    );
  }
);
