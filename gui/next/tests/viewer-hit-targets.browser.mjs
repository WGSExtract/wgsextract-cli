import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, settledBoundingBoxes } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function openViewer(t, theme, width, hasTouch = false) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const context = await browser.newContext({ viewport: { width, height: 1000 }, colorScheme: theme, hasTouch });
  t.after(() => context.close());
  const page = await context.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "viewer-hit-targets";
  });
  await page.route(
    (target) => target.origin !== url,
    (route) => route.abort()
  );
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        ui: "next",
        setupRevision: 4,
        remote: false,
        workspace: "/fixtures",
        network: { mode: "off", consent: "accepted", allowUpdateChecks: false },
        values: {},
      },
    })
  );
  await page.route("**/api/next/setup", (route) =>
    route.fulfill({ json: { revision: 4, cliRuntimeReady: true, steps: [], running: false } })
  );
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [], complete: true } }));
  await page.route("**/api/next/jobs/events*", (route) =>
    route.fulfill({ contentType: "text/event-stream", body: ": offline fixture\n\n" })
  );
  await page.route("**/api/manifest", (route) => route.fulfill({ json: { labels: { viewerStrings: {} } } }));
  await page.route("**/api/viewer/remote/status", (route) => route.fulfill({ json: {} }));
  await page.route("**/v1/library*", (route) =>
    route.fulfill({
      json: {
        version: "viewer-hit-targets",
        people: [],
        unassigned: [
          {
            id: "a".repeat(64),
            name: "synthetic.bam",
            kind: "BAM",
            location: "/fixtures/synthetic.bam",
            size_bytes: 200,
            status: "ready",
          },
        ],
      },
    })
  );
  await page.goto(`${url}/next/viewer`);
  await page.getByRole("heading", { name: "Genome viewer", exact: true }).waitFor();
  return page;
}

async function checkSourceDisclosure(t, theme, width, selector, bodySelector) {
  const page = await openViewer(t, theme, width);
  const details = page.locator(selector);
  const summary = details.locator("summary");
  const [row, hit] = await settledBoundingBoxes(page, [details, summary]);
  t.diagnostic(JSON.stringify({ row, summary: hit }));
  // Exercise the visibly padded row edges, not just the summary text.
  await page.mouse.click(row.x + 8, row.y + 8);
  assert.equal(await details.getAttribute("open"), "", "top row padding opens the disclosure");
  await summary.press("Enter");
  assert.equal(await details.getAttribute("open"), null, "Enter closes the disclosure");
  await page.mouse.click(row.x + row.width - 8, row.y + row.height - 8);
  assert.equal(await details.getAttribute("open"), "", "bottom row padding opens the disclosure");
  await summary.press("Space");
  assert.equal(await details.getAttribute("open"), null, "Space closes the disclosure");
  await summary.press("Enter");
  assert.equal(await details.getAttribute("open"), "", "Enter opens the disclosure");
  assert.equal(await summary.evaluate((el) => el === document.activeElement), true);
  const focus = await summary.evaluate((el) => {
    const style = globalThis.getComputedStyle(el);
    return { visible: el.matches(":focus-visible"), width: style.outlineWidth, offset: style.outlineOffset };
  });
  t.diagnostic(JSON.stringify({ focus }));
  assert.deepEqual(focus, { visible: true, width: "2px", offset: "-2px" }, "focus ring stays inside the source row");
  const [expandedSummary, firstControl] = await settledBoundingBoxes(page, [
    summary,
    details.locator(`${bodySelector} > :first-child`),
  ]);
  assert.equal(firstControl.x - expandedSummary.x, 16, "expanded content retains its horizontal inset");
  assert.ok(
    Math.abs(firstControl.y - expandedSummary.y - expandedSummary.height) < 1,
    "summary bottom padding supplies the original gap before expanded content"
  );
  assert.ok(hit.height >= 44, `summary hit height ${hit.height}px`);
  assert.ok(Math.abs(row.height - hit.height) <= 1, "summary covers the closed row apart from its border");
  await assertMainFits(page);
}

async function checkUnassignedTrack(t, theme, width, hasTouch) {
  const page = await openViewer(t, theme, width, hasTouch);
  const track = page.getByRole("button", { name: "Open synthetic.bam in genome viewer", exact: true });
  const [bounds] = await settledBoundingBoxes(page, [track]);
  t.diagnostic(JSON.stringify(bounds));
  assert.ok(bounds.height >= 44, `unassigned track hit height ${bounds.height}px is below 44px`);
  await assertMainFits(page);
}

// Literal declarations keep every case discoverable by the red/green gate.
test("#3278 manual source padding and focus at 390px in light", (t) =>
  checkSourceDisclosure(t, "light", 390, ".manual-files", "form"));
test("#3278 remote source padding and focus at 390px in light", (t) =>
  checkSourceDisclosure(t, "light", 390, ".remote-viewer", ".remote-body"));
test("#3278 manual source padding and focus at 1440px in light", (t) =>
  checkSourceDisclosure(t, "light", 1440, ".manual-files", "form"));
test("#3278 remote source padding and focus at 1440px in light", (t) =>
  checkSourceDisclosure(t, "light", 1440, ".remote-viewer", ".remote-body"));
test("#3278 unassigned Library track hit target at 390px in light", (t) =>
  checkUnassignedTrack(t, "light", 390, false));
test("#3278 unassigned Library track hit target with coarse pointer in light", (t) =>
  checkUnassignedTrack(t, "light", 1440, true));
test("#3278 manual source padding and focus at 390px in dark", (t) =>
  checkSourceDisclosure(t, "dark", 390, ".manual-files", "form"));
test("#3278 remote source padding and focus at 390px in dark", (t) =>
  checkSourceDisclosure(t, "dark", 390, ".remote-viewer", ".remote-body"));
test("#3278 manual source padding and focus at 1440px in dark", (t) =>
  checkSourceDisclosure(t, "dark", 1440, ".manual-files", "form"));
test("#3278 remote source padding and focus at 1440px in dark", (t) =>
  checkSourceDisclosure(t, "dark", 1440, ".remote-viewer", ".remote-body"));
test("#3278 unassigned Library track hit target at 390px in dark", (t) => checkUnassignedTrack(t, "dark", 390, false));
test("#3278 unassigned Library track hit target with coarse pointer in dark", (t) =>
  checkUnassignedTrack(t, "dark", 1440, true));
