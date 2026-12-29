import assert from "node:assert/strict";
import { availableParallelism } from "node:os";
import test, { after, before, describe } from "node:test";
import { launchBrowser } from "./browser.mjs";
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
    if (errors.length > 1) throw new AggregateError(errors, "Routing page teardown failed");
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
    op: "qc/coverage",
    status: "succeeded",
    created: "2026-12-06T10:00:00Z",
    started: "2026-12-06T10:00:01Z",
    finished: "2026-12-06T10:00:05Z",
    params: { input: "/data/Minoo_30x.cram" },
    result: { status: "succeeded", metrics: { mean_depth: 30.4 }, outputs: [] },
  };
}

async function setupCoverageFixture(page) {
  const requestedCoverageJobIds = [];
  await page.route("**/api/next/jobs/*/outputs", (route) => route.fulfill({ json: { files: [] } }));
  await page.route("**/api/next/jobs/*/coverage", (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-2);
    requestedCoverageJobIds.push(id);
    return route.fulfill({
      json: {
        summary: { job_id: id, scope: "whole_file", sampled: false, chromosomes: [] },
        bands_unavailable: true,
      },
    });
  });
  return requestedCoverageJobIds;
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
  await page.route(`**/api/next/jobs/${jobUuid}*`, (route) => route.fulfill({ json: job }));
  await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
  return await setupCoverageFixture(page);
}

describe("routing", { concurrency: SUITE_CONCURRENCY }, () => {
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
        throw errors.length === 1 ? errors[0] : new AggregateError(errors, "Routing suite setup failed");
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
    if (errors.length > 1) throw new AggregateError(errors, "Routing suite teardown failed");
  });

  test(
    "#2190: path routing supports navigation, deep reloads, back/forward, rename stability and privacy switch",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      page.setDefaultTimeout(12_000);
      let personName = "Minoo Bassari";
      const stateSaves = [];
      const requestedCoverageJobIds = await setupInstalledFixtures(page, {
        getPersonName: () => personName,
        stateSaves,
      });

      // 1. Navigate from Library -> Person -> Ancestry -> Tool -> Job with readable slugs (no # or 64-char hashes).
      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      const nav = page.getByRole("navigation", { name: "WGS Extract" });
      const personLink = nav.getByRole("link", { name: "Minoo Bassari", exact: true }); // locator-guard: dynamic — fixture person name
      await personLink.waitFor();
      const initialHref = await personLink.getAttribute("href");
      assert.match(initialHref, /^\/next\/people\/minoo-bassari-[0-9a-z]{6}$/);
      const suffix = initialHref.slice(initialHref.lastIndexOf("-") + 1);
      assert.equal(initialHref.includes(personHash), false);

      await personLink.click();
      await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, initialHref);
      assert.equal(new URL(page.url()).hash, "");
      assert.equal(await page.title(), "Minoo Bassari · WGS Extract");

      const ancestryLink = page.getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true });
      const ancestryHref = await ancestryLink.getAttribute("href");
      assert.match(
        ancestryHref,
        new RegExp(`^/next/task/haplogroups/minoo-bassari-${suffix}/minoo-30x-cram-[0-9a-z]{6}$`)
      );
      assert.equal(ancestryHref.includes(fileHash), false);
      await ancestryLink.click();
      await page.getByRole("heading", { level: 1, name: "Ancestry and lineage for Minoo Bassari" }).waitFor();
      assert.equal(new URL(page.url()).pathname, ancestryHref);

      // 2. Reload on a deep path (/next/task/haplogroups/<person>/<file>) and verify it renders cleanly.
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Ancestry and lineage for Minoo Bassari" }).waitFor();
      assert.equal(new URL(page.url()).pathname, ancestryHref);

      // 3. Browser Back and Forward work across History API entries.
      await page.goBack();
      await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, initialHref);

      await page.goBack();
      await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
      assert.equal(new URL(page.url()).pathname, "/next/");

      await page.goForward();
      await page.getByRole("heading", { level: 1, name: "Minoo Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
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
      const coverageResponse = await waitForApiResponse(page, url, `/api/next/jobs/${jobUuid}/coverage`, () =>
        jobLink.click()
      );
      assert.equal(coverageResponse.ok(), true);
      assert.equal((await coverageResponse.json()).summary.job_id, jobUuid);
      assert.deepEqual(requestedCoverageJobIds, [jobUuid]);
      await page.waitForURL(new RegExp(`/next/jobs/${jobUuid.slice(0, 8)}$`));
      assert.equal(page.url().includes(jobUuid), false);
      await page.reload({ waitUntil: "domcontentloaded" });
      assert.equal(new URL(page.url()).pathname, `/next/jobs/${jobUuid.slice(0, 8)}`);
      await page.getByRole("heading", { level: 1 }).waitFor();

      // 5. Slug rename stability: old slug resolves by suffix after person is renamed and canonicalizes URL.
      personName = "Minoo K. Bassari";
      await page.goto(`${url}${initialHref}`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      await page.waitForFunction(
        (expected) => globalThis.location.pathname === expected,
        `/next/people/minoo-k-bassari-${suffix}`
      );
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, `/next/people/minoo-k-bassari-${suffix}`);

      // 6. Privacy switch "Use names in links" hides person/file names in links and persists.
      await nav.getByRole("link", { name: "Settings", exact: true }).click();
      await page.getByRole("heading", { level: 1, name: "Settings", exact: true }).waitFor();
      const toggle = page.getByRole("checkbox", { name: /Use names in links/ });
      assert.equal(await toggle.isChecked(), true);
      const savedPrivacy = await waitForApiResponse(page, url, "/api/state/save", () => toggle.uncheck());
      assert.equal(savedPrivacy.ok(), true);
      assert.equal(
        stateSaves.some((entry) => entry?.state?.useNamesInLinks === false),
        true
      );

      const opaquePersonLink = nav.getByRole("link", { name: "Minoo K. Bassari", exact: true }); // locator-guard: dynamic — fixture person name
      assert.equal(await opaquePersonLink.getAttribute("href"), `/next/people/${suffix}`);
      await opaquePersonLink.click();
      await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, `/next/people/${suffix}`);
      assert.equal(page.url().toLowerCase().includes("minoo"), false);
      assert.equal(await page.title(), "Person · WGS Extract");

      const opaqueAncestryHref = await page
        .getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true })
        .getAttribute("href");
      assert.match(opaqueAncestryHref, new RegExp(`^/next/task/haplogroups/${suffix}/[0-9a-z]{6}$`));
      assert.equal(opaqueAncestryHref.toLowerCase().includes("minoo"), false);

      // Reloading with privacy mode off still resolves the person and keeps the opaque URL and generic title.
      await page.reload({ waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Minoo K. Bassari", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
      assert.equal(new URL(page.url()).pathname, `/next/people/${suffix}`);
      assert.equal(await page.title(), "Person · WGS Extract");

      // Unknown top-level path falls back safely to Library.
      await page.goto(`${url}/next/foo`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { level: 1, name: "Library", exact: true }).waitFor();
      assert.equal(new URL(page.url()).pathname, "/next/foo");

      // Turning "Use names in links" back on restores readable name slugs.
      await nav.getByRole("link", { name: "Settings", exact: true }).click();
      await page.getByRole("checkbox", { name: /Use names in links/ }).check();
      assert.equal(
        await nav.getByRole("link", { name: "Minoo K. Bassari", exact: true }).getAttribute("href"), // locator-guard: dynamic — fixture person name
        `/next/people/minoo-k-bassari-${suffix}`
      );
    }
  );

  for (const eventsSchedule of ["early", "late"]) {
    test(
      `#2190: colliding person/file/job IDs disambiguate links and reject ambiguous slugs safely (${eventsSchedule} global events)`,
      { timeout: 60_000 },
      async (t) => {
        const url = sharedUrl;
        const page = await openPage(t);
        page.setDefaultTimeout(12_000);
        await page.addInitScript(() => {
          globalThis.__GFC_API_TOKEN__ = "routing-collision-token";
          globalThis.localStorage.setItem("wgse-next-link-names", "false");
        });

        const id1 = "0652636882e74a1b9c5c2e2037aabb07";
        const id2 = "0652636982e74a1b9c5c2e2037aabb07";
        const collide1 = "sample-4437";
        const collide2 = "sample-7446";
        const job1Id = "550e8400-e29b-41d4-a716-446655440000";
        const job2Id = "550e8400-e29b-41d4-a716-446655440001";
        const requestedJobIds = [];

        const jobs = [
          {
            id: job1Id,
            op: "qc/coverage",
            status: "succeeded",
            created: "2026-12-06T10:00:00Z",
            finished: "2026-12-06T10:00:05Z",
            params: { input: "/data/first.cram" },
            result: { status: "succeeded", metrics: { mean_depth: 11.1 }, outputs: [] },
          },
          {
            id: job2Id,
            op: "qc/coverage",
            status: "succeeded",
            created: "2026-12-06T10:01:00Z",
            finished: "2026-12-06T10:01:05Z",
            params: { input: "/data/second.cram" },
            result: { status: "succeeded", metrics: { mean_depth: 22.2 }, outputs: [] },
          },
        ];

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
              useNamesInLinks: false,
              network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
            },
          })
        );
        await page.route("**/api/next/tools", (route) =>
          route.fulfill({ json: { tools: [], summary: { found: 0, total: 0 } } })
        );
        await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
        await page.route("**/v1/library*", (route) =>
          route.fulfill({
            json: {
              version: "rev-1",
              people: [
                { id: id1, name: "Minoo Bassari", files: [] },
                { id: id2, name: "Helen McDonald", files: [] },
                { id: collide1, name: "Alice Collide", files: [] },
                { id: collide2, name: "Bob Collide", files: [] },
              ],
              unassigned: [],
              unlisted: [],
            },
          })
        );
        await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
        await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) => {
          const pathname = new URL(route.request().url()).pathname;
          const id = pathname.split("/").pop();
          requestedJobIds.push(id);
          const found = jobs.find((item) => item.id === id);
          return found ? route.fulfill({ json: found }) : route.fulfill({ status: 404, json: { error: "not_found" } });
        });
        // Playwright checks the last registered route first: events is not a job ID.
        await page.route("**/api/next/jobs/events", (route) =>
          route.fulfill({ status: 404, json: { error: "not_found" } })
        );
        const requestedCoverageJobIds = await setupCoverageFixture(page);

        await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
        const nav = page.getByRole("navigation", { name: "WGS Extract" });

        // 1. Formerly colliding 06526368... and 06526369... get distinct opaque suffixes and open the exact right person.
        const minooHref = await nav.getByRole("link", { name: "Minoo Bassari", exact: true }).getAttribute("href"); // locator-guard: dynamic — fixture person name
        const helenHref = await nav.getByRole("link", { name: "Helen McDonald", exact: true }).getAttribute("href"); // locator-guard: dynamic — fixture person name
        assert.notEqual(minooHref, helenHref);
        await page.goto(`${url}${helenHref}`, { waitUntil: "domcontentloaded" });
        await page.getByRole("heading", { level: 1, name: "Helen McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

        // 2. Real 6-char collision pair ("5qwz0y") extends to 7-char unique slugs ("5qwz0yp" & "5qwz0y3").
        assert.equal(
          await nav.getByRole("link", { name: "Alice Collide", exact: true }).getAttribute("href"), // locator-guard: dynamic — fixture person name
          "/next/people/5qwz0yp"
        );
        assert.equal(
          await nav.getByRole("link", { name: "Bob Collide", exact: true }).getAttribute("href"), // locator-guard: dynamic — fixture person name
          "/next/people/5qwz0y3"
        );
        await nav.getByRole("link", { name: "Bob Collide", exact: true }).click(); // locator-guard: dynamic — fixture person name
        await page.getByRole("heading", { level: 1, name: "Bob Collide", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name

        // 3. Ambiguous 6-char person link shows ambiguous notice and NEVER selects Alice or Bob.
        await page.goto(`${url}/next/people/5qwz0y`, { waitUntil: "domcontentloaded" });
        await page.getByText("This link matches more than one item in the library.").waitFor();
        assert.equal(await page.getByRole("heading", { level: 1, name: "Alice Collide" }).count(), 0); // locator-guard: dynamic — fixture person name
        assert.equal(await page.getByRole("heading", { level: 1, name: "Bob Collide" }).count(), 0); // locator-guard: dynamic — fixture person name

        // 4. Colliding job UUIDs link to collision-safe full UUIDs and open the right job.
        await nav.getByRole("link", { name: /^Jobs/ }).click();
        await page.getByRole("heading", { level: 1, name: "Jobs", exact: true }).waitFor();
        const jobLinks = await page
          .getByRole("main")
          .locator('a[href^="/next/jobs/"]')
          .evaluateAll((nodes) => nodes.map((node) => node.getAttribute("href")));
        assert.ok(jobLinks.includes(`/next/jobs/${job1Id}`), `expected ${job1Id} in ${JSON.stringify(jobLinks)}`);
        assert.ok(jobLinks.includes(`/next/jobs/${job2Id}`), `expected ${job2Id} in ${JSON.stringify(jobLinks)}`);

        const coverageResponse = await waitForApiResponse(page, url, `/api/next/jobs/${job2Id}/coverage`, async () => {
          const job2Response = await waitForApiResponse(page, url, `/api/next/jobs/${job2Id}`, async () => {
            await page.locator(`a[href="/next/jobs/${job2Id}"]`).first().click();
            await page.waitForURL(new RegExp(`/next/jobs/${job2Id}$`));
          });
          assert.equal(job2Response.ok(), true);
        });
        assert.equal(coverageResponse.ok(), true);
        assert.equal((await coverageResponse.json()).summary.job_id, job2Id);
        assert.deepEqual(requestedCoverageJobIds, [job2Id]);
        await page.getByRole("heading", { level: 1 }).waitFor();
        assert.equal(requestedJobIds.includes(job2Id), true);

        // 5. Ambiguous 8-char job prefix rejects lookup without fetching either colliding job.
        requestedJobIds.length = 0;
        const eventsGate = Promise.withResolvers();
        t.after(() => eventsGate.resolve());
        // Release startup events immediately or hold them until the ambiguity notice.
        await page.route("**/api/next/jobs/events", async (route) => {
          if (eventsSchedule === "late") await eventsGate.promise;
          await route.fallback();
        });
        const eventsResponse = page.waitForResponse(
          (response) => new URL(response.url()).pathname === "/api/next/jobs/events"
        );
        eventsResponse.catch(() => {});
        await page.goto(`${url}/next/jobs/550e8400`, { waitUntil: "domcontentloaded" });
        if (eventsSchedule === "early") await eventsResponse;
        await page.getByText("This link matches more than one job. Open the job from Jobs.").waitFor();
        eventsGate.resolve();
        await eventsResponse;
        assert.deepEqual(requestedJobIds, []);
      }
    );
  }

  test(
    "#2279: listed-vs-cached short job ID collisions fail as ambiguous on Tools receipts and Jobs",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      page.setDefaultTimeout(12_000);

      const cachedId = "12345678-abcd-41d4-a716-446655440000";
      const listedId = "12345678-dead-41d4-a716-446655440000";
      const cachedOnlyId = "87654321-beef-41d4-a716-446655440000";
      const requestedJobIds = [];

      await page.addInitScript(
        (cachedIds) => {
          globalThis.__GFC_API_TOKEN__ = "routing-union-token";
          globalThis.sessionStorage.setItem("wgse-next-job-ids", JSON.stringify(cachedIds));
        },
        [cachedId, cachedOnlyId]
      );

      const listedJob = {
        id: listedId,
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-06T10:00:00Z",
        finished: "2026-12-06T10:00:05Z",
        params: { input: "/data/listed.cram" },
        result: { status: "succeeded", metrics: { mean_depth: 11.1 }, outputs: [] },
      };
      const cachedOnlyJob = {
        id: cachedOnlyId,
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-06T09:00:00Z",
        finished: "2026-12-06T09:00:05Z",
        params: { input: "/data/cached-only.cram" },
        result: { status: "succeeded", metrics: { mean_depth: 33.3 }, outputs: [] },
      };
      const allJobs = new Map([
        [listedId, listedJob],
        [cachedOnlyId, cachedOnlyJob],
      ]);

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
            useNamesInLinks: true,
            network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
          },
        })
      );
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({ json: { tools: [], summary: { found: 0, total: 0 } } })
      );
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
      await page.route("**/v1/library*", (route) =>
        route.fulfill({ json: { version: "rev-1", people: [], unassigned: [], unlisted: [] } })
      );
      await page.route("**/v1/ops", (route) =>
        route.fulfill({
          json: {
            ops: [
              {
                summary: "Fixture operation",
                certification: "Tested",
                command: "fixture",
                op: "qc/coverage",
                kind: "job",
                params: { properties: { input: { type: "string" } } },
              },
            ],
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [listedJob] } }));
      await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) => {
        const pathname = new URL(route.request().url()).pathname;
        const id = pathname.split("/").pop();
        requestedJobIds.push(id);
        const found = allJobs.get(id);
        return found ? route.fulfill({ json: found }) : route.fulfill({ status: 404, json: { error: "not_found" } });
      });
      const requestedCoverageJobIds = await setupCoverageFixture(page);
      // Registered after the catch-all so it wins: the passive jobs stream is not a job lookup.
      await page.route("**/api/next/jobs/events*", (route) =>
        route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
      );

      // 1. Tools receipt link with a listed-vs-cached 8-char collision rejects lookup without fetching either job.
      await page.goto(`${url}/next/task/check?tool=coverage-sample&op=qc%2Fcoverage&receipt=12345678`, {
        waitUntil: "domcontentloaded",
      });
      await page.getByText("This link matches more than one job. Open the job from Jobs.").waitFor();
      assert.deepEqual(requestedJobIds, []);

      // 2. Jobs detail link with the same listed-vs-cached collision also fails as ambiguous without fetching either job.
      await page.goto(`${url}/next/jobs/12345678`, { waitUntil: "domcontentloaded" });
      await page.getByText("This link matches more than one job. Open the job from Jobs.").waitFor();
      assert.deepEqual(requestedJobIds, []);

      // 3. A unique cached-only short receipt link still opens the cached job cleanly.
      const coverageResponse = await waitForApiResponse(page, url, `/api/next/jobs/${cachedOnlyId}/coverage`, () =>
        page.goto(`${url}/next/task/check?tool=coverage-sample&op=qc%2Fcoverage&receipt=87654321`, {
          waitUntil: "domcontentloaded",
        })
      );
      assert.equal(coverageResponse.ok(), true);
      assert.equal((await coverageResponse.json()).summary.job_id, cachedOnlyId);
      assert.deepEqual(requestedCoverageJobIds, [cachedOnlyId]);
      await page.getByRole("region", { name: "Job receipt" }).waitFor();
      assert.equal(requestedJobIds.includes(cachedOnlyId), true);
    }
  );

  test(
    "#2190: privacy mode canonicalizes tool, add-person, file-assignment, ?source= and ?from= routes",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      page.setDefaultTimeout(12_000);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "routing-privacy-token";
        globalThis.localStorage.setItem("wgse-next-link-names", "false");
      });

      const unassignedHash = "aaaa1111222233334444555566667777";
      const recipes = ["call/all", "call/small"].map((op) => ({
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op,
        kind: "job",
        params: { properties: { input: { type: "string", format: "path" } } },
      }));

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
            useNamesInLinks: false,
            network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
          },
        })
      );
      await page.route("**/api/next/tools", (route) =>
        route.fulfill({ json: { tools: [], summary: { found: 0, total: 0 } } })
      );
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
      await page.route("**/v1/library*", (route) =>
        route.fulfill({
          json: {
            ...makeLibrary("Minoo Bassari"),
            unassigned: [
              {
                id: unassignedHash,
                name: "Unassigned_Reads.bam",
                location: "/data/Unassigned_Reads.bam",
                kind: "BAM",
                tag: "BAM",
                size_bytes: 8_000_000,
                status: "ready",
                selection: { root: "root", path: "Unassigned_Reads.bam" },
              },
            ],
          },
        })
      );
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: recipes } }));
      await page.route("**/v1/ops/**", (route) =>
        route.fulfill({ json: recipes.find(({ op }) => route.request().url().endsWith(`/ops/${op}`)) })
      );
      await page.route("**/v1/estimate*", (route) =>
        route.fulfill({
          json: {
            ready: false,
            diagnostics: [
              { code: "tool_missing", severity: "error", tool: "freebayes", message: "Missing FreeBayes." },
            ],
          },
        })
      );

      // Discover the real opaque suffixes via Library links.
      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      const nav = page.getByRole("navigation", { name: "WGS Extract" });
      const personLink = nav.getByRole("link", { name: "Minoo Bassari", exact: true }); // locator-guard: dynamic — fixture person name
      const personHref = await personLink.getAttribute("href");
      const personSuf = personHref.split("/").pop();
      const assignHref = await page.locator('a[href^="/next/add/file/"]').first().getAttribute("href");
      const unassignedSuf = assignHref.split("/").pop();
      await personLink.click();
      const ancestryHref = await page
        .getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true })
        .getAttribute("href");
      const fileSuf = ancestryHref.split("/").pop();

      // 1. Named tool link with ?op= and ?source= canonicalizes to name-free form while preserving op.
      await page.goto(
        `${url}/next/task/variants/minoo-bassari-${personSuf}/minoo-30x-cram-${fileSuf}?op=call%2Fall&source=minoo-30x-cram-${fileSuf}`,
        { waitUntil: "domcontentloaded" }
      );
      const expectedToolPath = `/next/task/variants/${personSuf}/${fileSuf}`;
      await page.waitForFunction(
        ([path, expectedFileSuf]) => {
          const u = new URL(globalThis.location.href);
          return (
            u.pathname === path &&
            u.searchParams.get("op") === "call/all" &&
            u.searchParams.get("source") === expectedFileSuf
          );
        },
        [expectedToolPath, fileSuf]
      );
      assert.equal(page.url().toLowerCase().includes("minoo"), false);

      // 2. Named add-person link canonicalizes to name-free form.
      await page.goto(`${url}/next/add/minoo-bassari-${personSuf}`, { waitUntil: "domcontentloaded" });
      await page.waitForFunction((expected) => globalThis.location.pathname === expected, `/next/add/${personSuf}`);
      assert.equal(page.url().toLowerCase().includes("minoo"), false);

      // 3. Named file-assignment link canonicalizes to name-free form.
      await page.goto(`${url}/next/add/file/unassigned-reads-bam-${unassignedSuf}`, { waitUntil: "domcontentloaded" });
      await page.waitForFunction(
        (expected) => globalThis.location.pathname === expected,
        `/next/add/file/${unassignedSuf}`
      );
      assert.equal(page.url().toLowerCase().includes("unassigned-reads"), false);

      // 4. Named ?from= dependency URL canonicalizes to name-free form and keeps op.
      const namedFrom = `task/variants/minoo-bassari-${personSuf}/minoo-30x-cram-${fileSuf}?op=call%2Fall`;
      const expectedFrom = `task/variants/${personSuf}/${fileSuf}?op=call%2Fall`;
      await page.goto(`${url}/next/programs?tool=freebayes&from=${encodeURIComponent(namedFrom)}`, {
        waitUntil: "domcontentloaded",
      });
      await page.waitForFunction((expected) => {
        const u = new URL(globalThis.location.href);
        return u.searchParams.get("tool") === "freebayes" && u.searchParams.get("from") === expected;
      }, expectedFrom);
      assert.equal(page.url().toLowerCase().includes("minoo"), false);

      // #2907 A11: the existing canonical return URL belongs to one heading action.
      const returnLink = page
        .locator(".heading .utility-actions")
        .getByRole("link", { name: "Back to your task", exact: true });
      assert.equal(await returnLink.count(), 1);
      assert.equal(await returnLink.getAttribute("href"), `/next/${expectedFrom}`);

      // 5. Unresolved deleted person URL strips the name down to its suffix when names are off.
      await page.goto(`${url}/next/people/deleted-person-abc123`, { waitUntil: "domcontentloaded" });
      await page.waitForFunction((expected) => globalThis.location.pathname === expected, "/next/people/abc123");
      // #2907 A12: deleted people keep the Library heading and a plain empty recovery state.
      await page
        .locator(".empty-state")
        .getByRole("heading", { name: "This person isn’t available in the library.", exact: true })
        .waitFor();
      assert.equal(await page.locator(".page .heading h1").textContent(), "Library");
      assert.equal(await page.locator(".empty-state a").getAttribute("href"), "/next/");
      assert.equal(page.url().toLowerCase().includes("deleted"), false);
    }
  );

  test(
    "#2190: pre-library tool navigation preserves unresolved URL slugs until the library loads",
    { timeout: 60_000 },
    async (t) => {
      const url = sharedUrl;
      const page = await openPage(t);
      page.setDefaultTimeout(12_000);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "routing-prelibrary-token";
      });

      const recipes = ["call/all", "call/small"].map((op) => ({
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op,
        kind: "job",
        params: { properties: { input: { type: "string", format: "path" } } },
      }));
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
            useNamesInLinks: true,
            network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
          },
        })
      );
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
      await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: recipes } }));
      await page.route("**/v1/ops/**", (route) =>
        route.fulfill({ json: recipes.find(({ op }) => route.request().url().endsWith(`/ops/${op}`)) })
      );

      // First discover the exact slugs for Minoo and Minoo_30x.cram.
      let releaseLibrary;
      await page.route("**/v1/library*", async (route) => {
        if (releaseLibrary) await releaseLibrary.promise;
        await route.fulfill({ json: makeLibrary("Minoo Bassari") });
      });
      await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
      const nav = page.getByRole("navigation", { name: "WGS Extract" });
      const personSegment = (await nav.getByRole("link", { name: "Minoo Bassari", exact: true }).getAttribute("href")) // locator-guard: dynamic — fixture person name
        .split("/")
        .pop();
      await nav.getByRole("link", { name: "Minoo Bassari", exact: true }).click(); // locator-guard: dynamic — fixture person name
      const fileSegment = (
        await page.getByRole("link", { name: "Haplogroups and Ancestral Roots", exact: true }).getAttribute("href")
      )
        .split("/")
        .pop();

      // Now block /v1/library and load a deep tool URL with those slugs.
      releaseLibrary = Promise.withResolvers();
      try {
        await page.goto(`${url}/next/task/variants/${personSegment}/${fileSegment}`, { waitUntil: "domcontentloaded" });
        const callersLink = page.getByRole("link", { name: "Run several callers" });
        await callersLink.waitFor();

        // Before /v1/library resolves, the task's tool links and "Run several callers" MUST keep original segments verbatim.
        const deepVariantHref = await page
          .getByRole("navigation", { name: "Choose what to do" })
          .getByRole("link", { name: "DeepVariant" })
          .getAttribute("href");
        assert.equal(deepVariantHref, `/next/task/variants/${personSegment}/${fileSegment}?tool=deepvariant`);

        const callersHref = await callersLink.getAttribute("href");
        assert.equal(
          callersHref,
          `/next/task/variants/${personSegment}/${fileSegment}?tool=call-variants&op=call%2Fall&callers=several`
        );

        // Click "Run several callers" BEFORE /v1/library resolves.
        await callersLink.click();
        await page.waitForURL(new RegExp(`/next/task/variants/${personSegment}/${fileSegment}\\?.*callers=several`));
      } finally {
        releaseLibrary.resolve();
      }

      // Once /v1/library resolves, the selected file input resolves cleanly from the preserved segments.
      const matrix = page.getByRole("region", { name: "Run several callers" });
      await page.waitForFunction(() =>
        Array.from(document.querySelectorAll("input")).some((el) => el.value === "/data/Minoo_30x.cram")
      );
      assert.equal(
        await matrix.getByRole("textbox", { name: "Alignment (BAM or CRAM)" }).inputValue(),
        "/data/Minoo_30x.cram"
      );
    }
  );
});
