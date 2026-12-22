import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { launchBrowser, slugFor, assertMainFits } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "sequencing-person";
const fileId = "sequencing-file";
const jobId = "sequencing-coverage";
const summary = {
  job_id: jobId,
  scope: "whole_file",
  // Breadth is sampled, but read-count depth is exact.
  sampled: true,
  mean_depth: 30.4,
  depth_method: "read_counts",
  breadth_method: "sampled_windows",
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
  inputs: { paths: ["/fixture/sequence.bam"] },
  result: {
    status: "ok",
    inputs: [{ role: "input", path: "/fixture/sequence.bam" }],
    outputs: [],
    metrics: { reads_raw_m: 600, gbases_raw: 90, duplicates_marked: true, duplicate_pct: 2.5, sex: "Female" },
    details: {
      file_origin: {
        machine: "Illumina NovaSeq",
        platform: "illumina",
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

// A plain inspect is preferred for origin facts but has no coverage measurements.
const inspectJob = {
  ...job,
  id: "sequencing-inspect",
  op: "inspect",
  result: {
    status: "ok",
    inputs: job.result.inputs,
    outputs: [],
    details: { file_origin: job.result.details.file_origin },
  },
};

for (const surface of ["job", "person", "file", "person-inspect-only"]) {
  test(
    `#2908: SequencingDetails appears on the ${surface} page with saved fixture data`,
    { timeout: 120_000 },
    async (t) => {
      const inspectionOnly = surface === "person-inspect-only";
      const foreignInspect = {
        ...inspectJob,
        id: "other-inspect",
        finished: "2026-12-07T10:01:00Z",
        params: { input: "/fixture/other.bam" },
        inputs: { paths: ["/fixture/other.bam"] },
        result: {
          ...inspectJob.result,
          inputs: [{ role: "input", path: "/fixture/other.bam" }],
          details: { file_origin: { machine: "Other sequencer", platform: "DNBSEQ", paired: true, insert_size: 999 } },
        },
      };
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
                coverage: inspectionOnly ? undefined : summary,
              },
            ],
          },
        ],
        unassigned: [],
        unlisted: [],
      };
      if (inspectionOnly)
        library.people[0].files.push({
          id: "other-file",
          name: "other.bam",
          kind: "BAM",
          location: "/fixture/other.bam",
          size_bytes: 4096,
          status: "ready",
          build: "GRCh38",
          ref: "hs38DH",
        });
      for (const path of ["**/v1/library*", "**/api/next/library*"])
        await page.route(path, (route) => route.fulfill({ json: library }));
      for (const path of ["**/v1/jobs?*", "**/api/next/jobs?*"])
        await page.route(path, (route) => {
          const source = new URL(route.request().url()).searchParams.get("source");
          const receipts = inspectionOnly ? [inspectJob, foreignInspect] : [inspectJob, job];
          return route.fulfill({
            json: {
              jobs: source ? receipts.filter((receipt) => receipt.inputs.paths.includes(source)) : receipts,
              complete: true,
            },
          });
        });
      for (const prefix of ["v1", "api/next"]) {
        await page.route(`**/${prefix}/jobs/${foreignInspect.id}*`, (route) => route.fulfill({ json: foreignInspect }));
        await page.route(`**/${prefix}/jobs/${inspectJob.id}*`, (route) => route.fulfill({ json: inspectJob }));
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
          : surface.startsWith("person")
            ? `/next/people/${slugFor(personId)}`
            : `/next/people/${slugFor(personId)}/files/${slugFor(fileId)}`;
      await page.goto(`${url}${path}`);
      const coverage = page.getByRole("region", {
        name: surface === "job" ? "Coverage result" : "Coverage",
        exact: true,
      });
      const figure = coverage.getByRole("figure");
      const info = figure.getByRole("button", { name: "Mean depth", exact: true });
      const chartTooltip = page.getByRole("tooltip");
      if (!inspectionOnly) {
        await figure.waitFor();
        const note = "Mean depth by chromosome. Only chromosomes with depth measurements are shown.";
        const caption = figure.locator("figcaption");
        assert.equal(await caption.textContent(), note);
        assert.equal(await figure.getAttribute("aria-describedby"), await caption.getAttribute("id"));
        assert.equal(await caption.evaluate((element) => element.classList.contains("visually-hidden")), true);
        const target = await info.boundingBox();
        assert.ok(target.width >= 44 && target.height >= 44, `Chart info target is ${target.width}×${target.height}`);
        await info.focus();
        await chartTooltip.waitFor();
        assert.equal(await chartTooltip.innerText(), note);
        assert.equal(await info.getAttribute("aria-describedby"), await chartTooltip.getAttribute("id"));
        await page.keyboard.press("Escape");
        await chartTooltip.waitFor({ state: "hidden" });
        assert.equal(await info.evaluate((button) => button === document.activeElement), true);
        await info.press("Enter");
        await chartTooltip.waitFor();
        await info.press("Space");
        await chartTooltip.waitFor({ state: "hidden" });
        await info.evaluate((button) => button.blur());
      }
      const panel = page.getByRole("region", { name: "Sequencing details", exact: true });
      const output = new URL("../../../out/2907c/", import.meta.url);
      await mkdir(output, { recursive: true });
      if (surface.startsWith("person")) {
        const disclosure = coverage.locator("details").filter({ hasText: "Sequencing details" });
        assert.equal(await disclosure.getAttribute("open"), null);
        assert.equal(await panel.isVisible(), false);
        if (!inspectionOnly)
          assert.equal(await coverage.getByText("Mean depth: 30.4×", { exact: true }).isVisible(), true); // locator-guard: dynamic — fixture mean depth summary
        for (const theme of ["light", "dark"]) {
          await page.evaluate((value) => {
            document.documentElement.dataset.theme = value;
          }, theme);
          await coverage.screenshot({
            path: fileURLToPath(new URL(`sequencing-collapsed-${surface}-${theme}.png`, output)),
            animations: "disabled",
          });
        }
        await disclosure.locator("summary").click();
        assert.equal(await disclosure.getAttribute("open"), "");
      } else {
        assert.equal(await panel.locator("xpath=ancestor::details").count(), 0, `${surface} details stay inline`);
      }
      await panel
        .getByText("Illumina NovaSeq", { exact: true }) // locator-guard: dynamic — fixture sequencer estimate
        .waitFor({ timeout: 10000 })
        .catch(async (error) => {
          console.error(await page.locator("body").innerText());
          throw error;
        });
      if (inspectionOnly) {
        assert.equal(await figure.count(), 0, "Saved inspection facts do not include a coverage chart");
      }
      if (surface === "file") {
        await page
          .getByRole("region", { name: "File details & origin", exact: true })
          .getByRole("link", { name: "View report", exact: true })
          .waitFor();
      }
      const heading = panel.getByRole("heading", { name: "Sequencing details", level: 3, exact: true });
      assert.equal(await heading.count(), 1);
      assert.equal(
        await heading.evaluate((element) => element.classList.contains("visually-hidden")),
        surface.startsWith("person")
      );
      const content = await panel.innerText();
      if (inspectionOnly) {
        assert.match(content, /Illumina NovaSeq/);
        assert.match(content, /Illumina/);
        assert.match(content, /350 bp/);
        assert.doesNotMatch(content, /Other sequencer|DNBSEQ|999 bp/);
        const selection = page.getByRole("region", { name: "Coverage", exact: true }).getByLabel("Sequencing file");
        await selection.selectOption("other-file");
        await panel.getByText("Other sequencer", { exact: true }).waitFor(); // locator-guard: dynamic — another file's saved sequencer
        assert.doesNotMatch(await panel.innerText(), /Illumina NovaSeq|350 bp/);
        await selection.selectOption(fileId);
        await panel.getByText("Illumina NovaSeq", { exact: true }).waitFor(); // locator-guard: dynamic — selected file's saved sequencer
        assert.doesNotMatch(await panel.innerText(), /Other sequencer|DNBSEQ|999 bp/);
        assert.equal(starts, 0, "inspection-only details must not launch an analysis");
        return;
      }
      for (const value of [
        "Likely sequencer (estimate)",
        "150 bp",
        "350 bp",
        "600,000,000",
        "90",
        "1,000",
        "30.4×",
        "99.5%",
        "≈ 2.5%",
        "Illumina",
        "4 levels (binned)",
      ])
        assert.ok(content.includes(value), `Missing ${value} on ${surface}`);
      if (surface === "person") assert.doesNotMatch(content, /Biological sex/);
      else assert.match(content, /Female/);
      if (surface === "file") {
        assert.doesNotMatch(content, /Reference\n/);
        const origin = page.getByRole("region", { name: "File details & origin", exact: true });

        assert.match(await origin.innerText(), /Inspected/);
        assert.doesNotMatch(await origin.innerText(), /Inspect this file to read/);
        assert.equal(
          await page
            .getByRole("region", { name: "Coverage", exact: true })
            .getByText(/^Size:/)
            .count(),
          0
        );
      } else {
        assert.match(content, /hs38DH/);
        assert.equal(
          await panel.getByRole("link", { name: "Reference", exact: true }).getAttribute("href"),
          "/next/learn/glossary/reference"
        );
      }
      for (const label of ["Read layout", "Gigabases", "Average read length"]) {
        assert.equal(await panel.getByRole("button", { name: label, exact: true }).count(), 0);
      }
      assert.doesNotMatch(content, /Unknown|Not measured/);
      assert.equal(await panel.count(), 1);
      await panel.getByRole("button", { name: "Likely sequencer (estimate)", exact: true }).click();
      await page.getByRole("tooltip").waitFor();
      assert.match(await page.getByRole("tooltip").innerText(), /not a confirmed instrument/);
      await page.keyboard.press("Escape");
      await assertMainFits(page);
      assert.equal(starts, 0, "Displaying details must not start analysis");
      for (const theme of ["light", "dark"]) {
        await page.evaluate((value) => {
          document.documentElement.dataset.theme = value;
        }, theme);
        await coverage.screenshot({
          path: fileURLToPath(new URL(`sequencing-expanded-${surface}-${theme}.png`, output)),
          animations: "disabled",
        });
        await info.focus();
        await chartTooltip.waitFor();
        await page.screenshot({
          path: fileURLToPath(new URL(`sequencing-tooltip-${surface}-${theme}.png`, output)),
          animations: "disabled",
        });
        await page.keyboard.press("Escape");
        await info.evaluate((button) => button.blur());
      }
    }
  );
}
