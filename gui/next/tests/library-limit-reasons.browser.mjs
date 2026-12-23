import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, assertMainFits } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

test("truncated batch pickers preserve index, online-only and Y-DNA reasons", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 390, height: 900 } });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const people = [
    {
      id: "index",
      name: "Missing index",
      files: [
        {
          id: "index-file",
          name: "reads.bam",
          kind: "BAM",
          location: "/fixture/reads.bam",
          status: "ready",
          size_bytes: 20,
          readiness: { index: "missing" },
        },
      ],
    },
    {
      id: "online",
      name: "Online only",
      files: [
        {
          id: "online-file",
          name: "online.bam",
          kind: "BAM",
          location: "/fixture/online.bam",
          status: "online_only",
          size_bytes: 20,
        },
      ],
    },
    {
      id: "female",
      name: "Female evidence",
      files: [
        {
          id: "female-file",
          name: "female.bam",
          kind: "BAM",
          location: "/fixture/female.bam",
          status: "ready",
          size_bytes: 20,
          readiness: { index: "present" },
          y_sex_evidence: { value: "Female", method: "chrX/chrY depth", confidence: "medium", declared: false },
        },
      ],
    },
  ];
  await page.route(`${url}/v1/library*`, (route) =>
    route.fulfill({ json: { version: "fixture", people, unassigned: [], truncated: true } })
  );
  await page.goto(`${url}/next/tasks?batch=1`);
  const region = page.getByRole("region", { name: "Batch analysis", exact: true });
  await page.getByLabel("Analysis", { exact: true }).selectOption("qc/coverage");
  assert.equal(
    await region.getByText("Create an index for this person’s BAM or CRAM first.", { exact: true }).count(),
    1
  );
  const onlineRow = region
    .locator("li")
    .filter({ has: page.getByRole("checkbox", { name: "Online only", exact: true }) });
  assert.match(await onlineRow.innerText(), /download|available offline|online.only/i);
  await page.getByLabel("Analysis", { exact: true }).selectOption("lineage/y");
  const femaleRow = region
    .locator("li")
    .filter({ has: page.getByRole("checkbox", { name: "Female evidence", exact: true }) }); // locator-guard: dynamic — synthetic fixture name
  assert.match(await femaleRow.innerText(), /female.*Y|Y.*female/i);
  await assertMainFits(page);
});
