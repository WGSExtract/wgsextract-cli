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
