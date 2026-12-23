import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

for (const [task, op] of [
  ["trio", "vcf/trio"],
  ["relatives", "ancestry/relate"],
]) {
  test(`${task} links distinguish omitted files from listed incompatible files`, async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "person",
              name: "Synthetic person",
              files: [
                {
                  id: "listed",
                  name: "listed.vcf.gz",
                  kind: "VCF",
                  location: "/data/listed.vcf.gz",
                  size_bytes: 20,
                  status: "ready",
                  readiness: { index: "present" },
                },
                {
                  id: "incompatible",
                  name: "microarray.txt",
                  kind: "RAW",
                  location: "/data/microarray.txt",
                  size_bytes: 20,
                  status: "ready",
                },
              ],
            },
          ],
          unassigned: [],
          unlisted: [],
          truncated: true,
          version: "fixture",
        },
      })
    );
    await page.route("**/v1/ops", (route) =>
      route.fulfill({ json: { ops: [{ op, kind: "job", summary: "Synthetic operation" }] } })
    );
    await page.route(`**/v1/ops/${op}`, (route) =>
      route.fulfill({
        json: {
          op,
          kind: "job",
          summary: "Synthetic operation",
          certification: "Tested",
          command: "fixture",
          params:
            task === "trio"
              ? {
                  required: ["proband", "mother", "father"],
                  properties: Object.fromEntries(
                    ["proband", "mother", "father"].map((name) => [name, { type: "string", format: "path" }])
                  ),
                }
              : {
                  required: ["inputs"],
                  properties: { inputs: { type: "array", items: { type: "string", format: "path" } } },
                },
        },
      })
    );
    for (const id of ["omitted", "incompatible"]) {
      await page.goto(`${url}/next/task/${task}?source=${slugFor("listed")}&source=${slugFor(id)}`);
      const expected =
        id === "omitted"
          ? "A linked file is not listed in this incomplete Library."
          : "A linked file is not available for this operation. Review the selection.";
      await page.locator("main").getByText(expected, { exact: true }).waitFor();
      assert.equal(
        await page
          .locator("main")
          .getByText(
            id === "omitted"
              ? "A linked file is not available for this operation. Review the selection."
              : "A linked file is not listed in this incomplete Library.",
            { exact: true }
          )
          .count(),
        0
      );
    }
  });
}
