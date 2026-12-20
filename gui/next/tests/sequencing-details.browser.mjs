import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { launchBrowser, slugFor, assertMainFits } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "sequencing-person";
const fileId = "sequencing-file";
const jobId = "sequencing-coverage";
const summary = {
  job_id: jobId,
  scope: "whole_file",
  sampled: false,
  mean_depth: 30.4,
  depth_method: "read_counts",
  breadth_method: "exact",
  n_gaps_excluded: true,
  read_length: 150,
  paired: true,
  mapped_pct: 99.2,
  sex_evidence: { value: "Female", method: "chrX/chrY depth", confidence: "high" },
  chromosomes: [{ name: "chr1", depth: 30.4, breadth_pct: 99.5 }],
};
const job = {
  id: jobId,
  op: "qc/coverage",
  status: "succeeded",
  created: "2026-12-06T10:00:00Z",
  finished: "2026-12-06T10:01:00Z",
  params: { input: "/fixture/sequence.bam" },
  result: {
    status: "ok",
    inputs: [{ role: "input", path: "/fixture/sequence.bam" }],
    outputs: [],
    metrics: { reads_raw_m: 600, gbases_raw: 90, duplicates_marked: true, duplicate_pct: 2.5, sex: "Female" },
    details: {
      file_origin: {
        machine: "Illumina NovaSeq",
        machine_source: "read_name",
        read_length: 150,
        paired: true,
        insert_size: 350,
        reference: "hs38DH",
      },
      alignment_health: { quality_levels: 4 },
      chromosomes: [{ "Seq Name": "Total", "Model N Len": "1000", "Breadth Coverage": "99.5%" }],
    },
  },
};

for (const surface of ["job", "person", "file"]) {
  test(
    `#2908: SequencingDetails appears on the ${surface} page with saved fixture data`,
    { timeout: 120_000 },
    async (t) => {
      const url = await startPreview(t);
      const browser = await launchBrowser(t);
      const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
      t.after(() => context.close());
      const page = await context.newPage();
      page.on("pageerror", (error) => console.error(error.message));
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({
          json: {
            remote: false,
            useNamesInLinks: false,
            network: { consent: "deferred", mode: "off", detectedCost: "unconstrained", allowUpdateChecks: false },
            values: { keep_awake: false },
          },
        })
      );
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "sequencing-test";
      });
      const library = {
        version: "v1",
        people: [
          {
            id: personId,
            name: "Sequence Person",
            files: [
              {
                id: fileId,
                name: "sequence.bam",
                kind: "BAM",
                location: "/fixture/sequence.bam",
                size_bytes: 4096,
                status: "ready",
                build: "GRCh38",
                ref: "hs38DH",
                coverage: summary,
              },
            ],
          },
        ],
        unassigned: [],
        unlisted: [],
      };
      for (const path of ["**/v1/library*", "**/api/next/library*"])
        await page.route(path, (route) => route.fulfill({ json: library }));
      for (const path of ["**/v1/jobs?*", "**/api/next/jobs?*"])
        await page.route(path, (route) => route.fulfill({ json: { jobs: [job], complete: true } }));
      for (const prefix of ["v1", "api/next"]) {
        await page.route(`**/${prefix}/jobs/${jobId}*`, (route) => route.fulfill({ json: job }));
        await page.route(`**/${prefix}/jobs/${jobId}/coverage`, (route) =>
          route.fulfill({ json: { summary, bands_unavailable: true } })
        );
        await page.route(`**/${prefix}/jobs/${jobId}/outputs`, (route) => route.fulfill({ json: { files: [] } }));
      }
      let starts = 0;
      await page.route("**/v1/ops/**", (route) => {
        if (route.request().method() === "POST") starts++;
        return route.continue();
      });
      const path =
        surface === "job"
          ? `/next/jobs/${jobId}`
          : surface === "person"
            ? `/next/people/${slugFor(personId)}`
            : `/next/people/${slugFor(personId)}/files/${slugFor(fileId)}`;
      await page.goto(`${url}${path}`);
      const panel = page.getByRole("region", { name: "Sequencing details", exact: true });
      await panel
        .getByText("Illumina NovaSeq", { exact: true }) // locator-guard: dynamic — fixture sequencer estimate
        .waitFor({ timeout: 10000 })
        .catch(async (error) => {
          console.error(await page.locator("body").innerText());
          throw error;
        });
      const content = await panel.innerText();
      for (const value of [
        "Likely sequencer (estimate)",
        "150 bp",
        "350 bp",
        "600,000,000",
        "90",
        "hs38DH",
        "1,000",
        "30.4×",
        "99.5%",
        "2.5%",
        "4 levels (binned)",
        "Female",
      ])
        assert.ok(content.includes(value), `Missing ${value} on ${surface}`);
      assert.doesNotMatch(content, /Unknown|Not measured/);
      assert.equal(await panel.count(), 1);
      await panel.getByRole("button", { name: "Likely sequencer (estimate)", exact: true }).click();
      await page.getByRole("tooltip").waitFor();
      assert.match(await page.getByRole("tooltip").innerText(), /not a confirmed instrument/);
      await page.keyboard.press("Escape");
      await assertMainFits(page);
      assert.equal(starts, 0, "Displaying details must not start analysis");
      const output = new URL("../../../out/2908/", import.meta.url);
      await mkdir(output, { recursive: true });
      for (const theme of ["light", "dark"]) {
        await page.evaluate((value) => {
          document.documentElement.dataset.theme = value;
        }, theme);
        await panel.screenshot({ path: new URL(`${surface}-${theme}.png`, output).pathname, animations: "disabled" });
      }
    }
  );
}
