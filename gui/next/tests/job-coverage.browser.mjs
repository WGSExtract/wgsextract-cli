import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("#2907 D8: JobCoverage shares only known matching gap handling", { timeout: 60_000 }, async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell";
  });
  await page.route("**/api/next/settings", (route) => route.fulfill({ json: { remote: false } }));
  const job = { id: "gap-coverage", op: "qc/coverage", status: "succeeded", created: "2026-12-15", result: {} };
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
  await page.route("**/api/next/jobs/gap-coverage?connect=1", (route) => route.fulfill({ json: job }));
  let summaryGap;
  let bandsGap;
  let hasMethod = true;
  await page.route("**/api/next/jobs/gap-coverage/coverage", (route) =>
    route.fulfill({
      json: {
        summary: {
          scope: "whole_file",
          sampled: false,
          chromosomes: [],
          depth_method: hasMethod ? "read_counts" : undefined,
          n_gaps_excluded: summaryGap,
        },
        bands: { rows: [], n_gaps_excluded: bandsGap },
      },
    })
  );
  for (const [summaryFlag, bandsFlag, method, counts] of [
    [true, true, true, [1, 0, 0]],
    [false, false, true, [0, 1, 0]],
    [true, false, true, [1, 1, 0]],
    [false, true, true, [1, 1, 0]],
    [undefined, true, true, [1, 0, 1]],
    [true, undefined, true, [1, 0, 1]],
    [undefined, undefined, true, [0, 0, 2]],
    [true, true, false, [1, 0, 0]],
  ]) {
    summaryGap = summaryFlag;
    bandsGap = bandsFlag;
    hasMethod = method;
    await page.goto(`${url}/next/jobs/gap-coverage`);
    const coverage = page.getByRole("region", { name: "Coverage result", exact: true });
    await coverage.getByRole("heading", { name: "Depth bands", exact: true }).waitFor();
    // #2907 D8: count each explanation exactly; unknown methods cannot be merged.
    const paragraphs = await coverage.locator("p").allTextContents();
    for (const [index, label] of [
      "Reference N gaps excluded",
      "Reference N gaps not excluded",
      "N-gap handling was not recorded",
    ].entries()) {
      assert.equal(
        paragraphs.filter((text) => text.includes(label)).length,
        counts[index],
        `${summaryFlag}/${bandsFlag}/${method}: ${label}`
      );
    }
  }
});
