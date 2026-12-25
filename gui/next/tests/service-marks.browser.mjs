import test from "node:test";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import assert from "node:assert/strict";
import { launchBrowser, assertMainFits } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
test(
  "#2907: Y and mtDNA external links show local service marks, labels and indicators in both themes",
  { timeout: 120000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    const externalRequests = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(url)) externalRequests.push(request.url());
    });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/v1/library?include_unlisted=1", (r) => r.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route("**/api/next/jobs?*", (r) => r.fulfill({ json: { jobs: [] } }));
    const jobs = {
      "y-res": {
        id: "y-res",
        op: "lineage/y",
        status: "succeeded",
        result: { metrics: { haplogroup: "R1b1", haplogroup_marker: "M-leaf", qc_score: 1 } },
      },
      "mt-res": {
        id: "mt-res",
        op: "lineage/mt",
        status: "succeeded",
        result: { metrics: { haplogroup: "H1a+152", haplogroup_quality: 0.99 } },
      },
    };
    await page.route(/\/api\/next\/jobs\/(y-res|mt-res)\?connect=1$/, (r) =>
      r.fulfill({ json: jobs[new URL(r.request().url()).pathname.split("/").at(-1)] })
    );
    await page.route(/\/v1\/jobs\/(y-res|mt-res)$/, (r) =>
      r.fulfill({ json: jobs[new URL(r.request().url()).pathname.split("/").at(-1)] })
    );
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        for (const kind of ["y", "mt"]) {
          await page.goto(`${url}/next/jobs/${kind}-res`);
          await page.getByRole("button", { name: "HRAS", exact: true }).waitFor();
          await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, theme);
          await assertMainFits(page);
          const group = page.locator(".lineage-external-links");
          const output = new URL("../../../out/2907i/", import.meta.url);
          await mkdir(output, { recursive: true });
          await group.screenshot({
            path: fileURLToPath(new URL(`review-service-${kind}-${theme}-${width}.png`, output)),
          });
          const expectedMarks =
            kind === "y"
              ? [
                  ["yfull", "YFull"],
                  ["hras", "HRAS"],
                  ["ftdna", "FTDNA"],
                ]
              : [
                  ["hras", "HRAS"],
                  ["ftdna", "FTDNA"],
                ];
          for (const [service, label] of expectedMarks) {
            const button = group.getByRole("button", { name: label, exact: true });
            const mark = button.locator(`img[data-service-mark="${service}"]`);
            assert.equal(await mark.count(), 1);
            assert.equal(await mark.getAttribute("alt"), "");
            assert.equal(await mark.getAttribute("aria-hidden"), "true");
            assert.equal(await button.locator("svg").count(), 1, "external-link indicator remains");
            assert.ok(await button.getAttribute("title"), "disclosure remains");
            const image = await mark.evaluate((img) => ({
              loaded: img.complete && img.naturalWidth > 0,
              local: img.src.startsWith("data:") || new URL(img.src).origin === globalThis.location.origin,
              width: img.getBoundingClientRect().width,
              height: img.getBoundingClientRect().height,
              background: globalThis.getComputedStyle(img).backgroundColor,
            }));
            assert.deepEqual(image, {
              loaded: true,
              local: true,
              width: 16,
              height: 16,
              background: "rgb(255, 255, 255)",
            });
          }
        }
      }
    }
    assert.deepEqual(externalRequests, []);
  }
);
