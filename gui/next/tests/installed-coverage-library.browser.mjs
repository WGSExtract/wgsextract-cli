import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { assertLibraryCoverage, libraryPersonRow } from "./installed-coverage-library.mjs";

const exactJobId = "coverage-exact";
const personId = "synthetic-reginald";
const fileId = "synthetic-cram";
const measured = {
  job_id: exactJobId,
  scope: "whole_file",
  sampled: false,
  mean_depth: 0.0083,
  depth_method: "read_counts",
  chromosomes: [],
};

function libraryFixture(coverage) {
  return {
    people: [
      {
        id: "synthetic-gordon",
        name: "Gordon",
        files: [
          {
            id: "gordon-cram",
            name: "gordon.cram",
            kind: "CRAM",
            status: "ready",
            size_bytes: 100,
            coverage: { ...measured, mean_depth: 20 },
          },
        ],
      },
      {
        id: personId,
        name: "Reginald",
        files: [
          {
            id: fileId,
            name: "reginald-mcdonald.GRCh38.30x.cram",
            kind: "CRAM",
            status: "ready",
            size_bytes: 100,
            coverage,
          },
        ],
      },
    ],
    unassigned: [],
    unlisted: [],
    version: "synthetic-coverage",
    truncated: false,
  };
}

test(
  "installed-coverage Library locators survive People reload and reject other depth cells",
  { timeout: 120_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ locale: "en-US" });
    await page.route("**/*", (route) =>
      new URL(route.request().url()).origin === url ? route.continue() : route.abort()
    );
    let coverage;
    await page.route("**/v1/library*", (route) => route.fulfill({ json: libraryFixture(coverage) }));
    await page.goto(`${url}/next/`);
    const row = libraryPersonRow(page, "Reginald");
    await row.waitFor({ timeout: 2_000 });
    const depthCell = row.getByRole("cell", { name: "<0.1×", exact: true }); // locator-guard: dynamic — formatted synthetic mean depth
    assert.equal(await depthCell.count(), 0);
    assert.equal(await row.getByRole("link", { name: "reginald-mcdonald.GRCh38.30x.cram", exact: true }).count(), 0); // locator-guard: dynamic — synthetic filename absent from People view

    coverage = { ...measured };
    await page.goto(`${url}/next/`);
    await depthCell.waitFor();
    assert.equal(await libraryPersonRow(page, "Gordon").getByRole("cell", { name: "20×", exact: true }).count(), 1); // locator-guard: dynamic — another person's synthetic depth
    assert.equal(await libraryPersonRow(page, "Gordon").getByRole("cell", { name: "<0.1×", exact: true }).count(), 0); // locator-guard: dynamic — must not match another person's depth

    const allFiles = page.getByRole("radio", { name: "All files", exact: true });
    await allFiles.focus();
    await allFiles.press("Space");
    assert.equal(await allFiles.isChecked(), true);
    await page.getByRole("link", { name: "reginald-mcdonald.GRCh38.30x.cram", exact: true }).waitFor(); // locator-guard: dynamic — synthetic filename in Files view
    await page.goto(`${url}/next/`);
    await depthCell.waitFor();
    assert.equal(await page.getByRole("radio", { name: "People", exact: true }).isChecked(), true);

    for (const [label, value, expectedCell] of [
      ["missing", undefined, undefined],
      ["zero", { ...measured, mean_depth: 0 }, "0×"],
      ["larger", { ...measured, mean_depth: 0.2 }, "0.2×"],
      ["sampled", { ...measured, sampled: true, depth_method: "sampled_windows" }, "≈ <0.1×"],
    ]) {
      coverage = value;
      await page.goto(`${url}/next/`);
      await row.waitFor();
      if (expectedCell) await row.getByRole("cell", { name: expectedCell, exact: true }).waitFor();
      assert.equal(await depthCell.count(), 0, label);
    }
  }
);

test("installed-coverage checks original CRAM and exact whole-file job mean, not rounded text", () => {
  const outcome = { summary: { ...measured } };
  const verify = (library, result = outcome) => assertLibraryCoverage(library, personId, fileId, exactJobId, result);
  verify(libraryFixture({ ...measured }));
  for (const [label, override, error] of [
    ["quick job", { job_id: "coverage-quick" }, /exact job ID/],
    ["regional", { scope: "region" }, /whole-file scope/],
    ["sampled", { sampled: true }, /measured, not sampled/],
    ["missing mean", { mean_depth: undefined }, /positive mean depth/],
    ["zero", { mean_depth: 0 }, /positive mean depth/],
    ["large", { mean_depth: 0.2 }, /positive mean depth/],
    ["wrong small value", { mean_depth: 0.009 }, /equal the exact job result/],
  ]) {
    assert.throws(() => verify(libraryFixture({ ...measured, ...override })), error, `Library: ${label}`);
    assert.throws(
      () => verify(libraryFixture({ ...measured }), { summary: { ...measured, ...override } }),
      error,
      `Job result: ${label}`
    );
  }
  assert.throws(() => verify(libraryFixture()), /coverage must exist/);
  const replaced = libraryFixture({ ...measured });
  replaced.people[1].files[0].id = "replacement-cram";
  assert.throws(() => verify(replaced), /Original CRAM/);
  const moved = libraryFixture({ ...measured });
  moved.people[0].files.push(moved.people[1].files.pop());
  assert.throws(() => verify(moved), /Original CRAM/);
});
