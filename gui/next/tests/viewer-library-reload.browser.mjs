import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test, { before, after } from "node:test";
import { buildClassicClient } from "./classic-client-build.mjs";

import { launchBrowser } from "./browser.mjs";

let client;
before(async () => {
  client = await buildClassicClient();
});
after(() => client?.dispose());

// Serve the compiled viewer and its public track-bar renderer, without genomic input or igv decoding.
test("a failed viewer Library reload clears the previous incomplete-list notice", async (t) => {
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const origin = "http://127.0.0.1:48120";
  let requests = 0;
  await page.route(`${origin}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/viewer")
      return route.fulfill({
        contentType: "text/html",
        body: '<meta name="gfc-api-token" content="test-shell"><main id="genome-viewer"></main><script type="module" src="/web/src/client/genome-viewer.js"></script>',
      });
    if (path === "/api/manifest")
      return route.fulfill({
        json: {
          labels: {
            viewerStrings: {
              title: "Genome viewer",
              close: "Close",
              addTrackTitle: "Add track",
              addTrackLoading: "Loading tracks",
              addTrackEmpty: "No compatible library tracks found.",
              addTrackNotListed: "Not found among the listed people and files.",
              addTrackIncomplete: "Some people and files aren’t listed.",
            },
          },
        },
      });
    if (path === "/api/viewer/library-tracks")
      return ++requests === 1
        ? route.fulfill({ json: { groups: [], truncated: true } })
        : route.fulfill({ status: 503, json: { error: "Unavailable" } });
    if (path.startsWith("/web/") || path.startsWith("/shared/"))
      return route.fulfill({
        contentType: "text/javascript",
        body: await readFile(client.root + path, "utf8"),
      });
    return route.fulfill({ status: 404 });
  });
  await page.goto(`${origin}/viewer`);
  await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
  await page.evaluate(async () => {
    const { renderTrackBar } = await import("/web/src/client/genome-viewer-tracks.js");
    renderTrackBar(document.querySelector("[data-track-bar]"), [], {
      canAddTrack: true,
      addTrackLabel: "Add track",
      addTrackTooltip: "Add track",
      hideLabel: "Hide",
      showLabel: "Show",
    });
  });
  await page.getByRole("button", { name: "+ Add track", exact: true }).click(); // locator-guard: dynamic — label from the test's own manifest
  const dialog = page.getByRole("dialog", { name: "Add track", exact: true });
  const notice = dialog.locator("[data-library-incomplete]");
  await notice.waitFor();
  assert.equal(await notice.textContent(), "Some people and files aren’t listed.");
  await dialog.getByRole("button", { name: "Close", exact: true }).last().click();
  await page.getByRole("button", { name: "+ Add track", exact: true }).click(); // locator-guard: dynamic — label from the test's own manifest
  await dialog.getByText("No compatible library tracks found.", { exact: true }).waitFor();
  assert.equal(await notice.isVisible(), false);
  assert.equal(await notice.textContent(), "");
  assert.equal(requests, 2);
});

test(
  "#2294 late Add track load is removed from its original browser after a Library switch",
  { timeout: 30000 },
  async (t) => {
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    const origin = "http://127.0.0.1:48120";
    const track = (name) => ({ name, type: "alignment", format: "bam", url: `/${name}`, indexURL: `/${name}.bai` });
    const addRequests = [];
    try {
      await page.addInitScript(() => {
        const held = Promise.withResolvers();
        const state = { browsers: [], entered: false, lateTrack: null, release: () => held.resolve(state.lateTrack) };
        globalThis.viewerTrackLoad = state;
        globalThis.igv = {
          createBrowser: async () => {
            const instance = {
              genome: {},
              trackViews: [],
              loads: [],
              removals: [],
              disposed: false,
              on() {},
              search: async () => true,
              loadTrack(config) {
                instance.loads.push(config.name);
                const loaded = {
                  ...config,
                  alignmentTrack: { getClickedObject() {}, popupData() {} },
                  coverageTrack: { getClickedObject() {} },
                };
                if (config.name === "late.bam") {
                  state.lateTrack = { ...loaded, marker: "held-late-track" };
                  state.entered = true;
                  return held.promise;
                }
                return Promise.resolve(loaded);
              },
              removeTrack(loaded) {
                instance.removals.push(loaded);
              },
            };
            state.browsers.push(instance);
            return instance;
          },
          removeBrowser(instance) {
            instance.disposed = true;
          },
        };
      });
      await page.route(`${origin}/**`, async (route) => {
        const path = new URL(route.request().url()).pathname;
        if (path === "/viewer")
          return route.fulfill({
            contentType: "text/html",
            body: '<meta name="gfc-api-token" content="test-shell"><main id="genome-viewer"></main><script type="module" src="/web/src/client/genome-viewer.js"></script>',
          });
        if (path === "/api/manifest")
          return route.fulfill({ json: { labels: { viewerStrings: { title: "Genome viewer", close: "Close" } } } });
        if (path === "/api/viewer/close") return route.fulfill({ json: {} });
        if (path === "/api/viewer/open") {
          const name = route.request().postDataJSON().path.slice(1);
          return route.fulfill({
            json: {
              id: name,
              locus: "chr1:1-4",
              files: {
                reference: { fastaURL: "/reference.fa", indexURL: "/reference.fa.fai" },
                tracks: [track(name)],
              },
            },
          });
        }
        if (path === "/api/viewer/library-tracks")
          return route.fulfill({
            json: {
              groups: [
                {
                  id: "person",
                  label: "Person",
                  tracks: [{ name: "late.bam", path: "/late.bam", kind: "BAM", status: "ready" }],
                },
              ],
            },
          });
        if (path === "/api/viewer/add-track") {
          addRequests.push(route.request().postDataJSON());
          return route.fulfill({ json: { track: track("late.bam") } });
        }
        if (path.startsWith("/web/") || path.startsWith("/shared/"))
          return route.fulfill({ contentType: "text/javascript", body: await readFile(client.root + path, "utf8") });
        return route.fulfill({ status: 404 });
      });
      await page.goto(`${origin}/viewer`);
      const library = page.locator("[data-library]");
      const pills = page.locator("[data-track-toggle] .viewer-track-name");
      const dialog = page.locator("[data-add-track-dialog]");
      const closeDialog = dialog.locator("[data-dialog-close]").last();
      const latePick = dialog.locator('[data-pick-track="/late.bam"]');
      await library.locator('[name="library-path"]').fill("/a.bam");
      await library.locator("button[type=submit]").click();
      await pills.filter({ hasText: "a.bam" }).waitFor();
      await library.locator("button[type=submit]:enabled").waitFor();
      await page.locator("[data-add-track]").click();
      await latePick.click();
      // The API response has already passed the first identity guard; hold only igv's load.
      await page.waitForFunction(() => globalThis.viewerTrackLoad.entered);
      assert.deepEqual(addRequests, [{ id: "a.bam", path: "/late.bam" }]);
      assert.deepEqual(await page.evaluate(() => globalThis.viewerTrackLoad.browsers[0].loads), ["a.bam", "late.bam"]);

      await closeDialog.click();
      await library.locator('[name="library-path"]').fill("/b.bam");
      await library.locator("button[type=submit]").click();
      await pills.filter({ hasText: "b.bam" }).waitFor();
      await library.locator("button[type=submit]:enabled").waitFor();
      assert.deepEqual(await page.evaluate(() => globalThis.viewerTrackLoad.browsers.map((item) => item.disposed)), [
        true,
        false,
      ]);
      await page.locator("[data-add-track]").click();
      await latePick.waitFor();
      assert.equal(await latePick.isEnabled(), true);
      assert.deepEqual(await pills.allTextContents(), ["b.bam"]);
      assert.equal(await library.locator('[name="extra-tracks"]').inputValue(), "");

      const snapshot = await page.evaluate(async () => {
        const state = globalThis.viewerTrackLoad;
        state.release();
        // A task checkpoint drains both loadLocalTrack and its caller's promise continuations.
        await new Promise((resolve) => {
          const channel = new globalThis.MessageChannel();
          channel.port1.onmessage = () => {
            channel.port1.close();
            channel.port2.close();
            resolve();
          };
          channel.port2.postMessage(null);
        });
        return {
          // Compare object identity, not just the name passed to removeTrack.
          removals: state.browsers.map((item) => item.removals.map((loaded) => loaded === state.lateTrack)),
          pills: [...document.querySelectorAll("[data-track-toggle] .viewer-track-name")].map(
            (item) => item.textContent
          ),
          extraTracks: document.querySelector('[data-library] [name="extra-tracks"]').value,
          dialogOpen: document.querySelector("[data-add-track-dialog]").open,
        };
      });
      // One assertion reports cleanup AND contamination rather than stopping at missing cleanup.
      assert.deepEqual(snapshot, { removals: [[true], []], pills: ["b.bam"], extraTracks: "", dialogOpen: true });
      await closeDialog.click();
      await page.locator("[data-add-track]").click();
      await latePick.waitFor();
      assert.equal(await latePick.isEnabled(), true, "the late path must not enter B's loaded-track set");
      assert.deepEqual(pageErrors, []);
    } finally {
      try {
        await page.evaluate(() => globalThis.viewerTrackLoad?.release()).catch(() => {});
      } finally {
        await page.close();
      }
    }
  }
);
