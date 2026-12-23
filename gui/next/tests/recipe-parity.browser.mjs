import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { withPausedPollClock } from "./poll-clock.mjs";

const { toolTaskHref } = await import("../src/tasks/routes.ts");

const path = { type: "string", format: "path" };
const text = { type: "string" };
const toggle = { type: "boolean", default: false };
const enumField = (...values) => ({ type: "string", enum: values });

async function chooseRadio(page, name) {
  const radio = page.getByRole("radio", { name, exact: true });
  await radio.press("Space");
  assert.ok(await radio.isChecked());
}

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function advancePoll(page, getCount, matchResponse, expectedIntervalMs) {
  const before = getCount();
  const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedIntervalMs / 2)));
  const response = page.waitForResponse(matchResponse, { timeout: 5_000 });
  void response.catch(() => undefined);
  return withPausedPollClock(page, maxBudgetMs, async (advanced) => {
    while (getCount() === before && advanced < maxBudgetMs) {
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (getCount() > before) break;
      const step = Math.min(tickMs, maxBudgetMs - advanced);
      await page.clock.fastForward(step);
      advanced += step;
    }
    // Fake time drives the timer, not real request/response delivery.
    const settled = await response;
    assert.ok(getCount() > before, `Expected poll within ${maxBudgetMs}ms of fake time`);
    await settled.finished();
    return settled;
  });
}

async function triggerDebouncedEstimate(page, trigger, matchRequest, expectedDelayMs = 400) {
  const maxBudgetMs = expectedDelayMs + Math.min(1_000, expectedDelayMs);
  const tickMs = Math.min(200, Math.max(100, Math.floor(expectedDelayMs / 2)));
  const isMatch = (request) =>
    new URL(request.url()).pathname === "/v1/estimate" && request.method() === "POST" && matchRequest(request);
  let startedRequest = null;
  const onRequest = (request) => {
    if (!startedRequest && isMatch(request)) startedRequest = request;
  };
  page.on("request", onRequest);
  const response = page.waitForResponse(
    (res) => (startedRequest ? res.request() === startedRequest : isMatch(res.request())),
    { timeout: 5_000 }
  );
  void response.catch(() => undefined);
  let paused = false;
  try {
    await trigger();
    await page.evaluate(
      () => new Promise((resolve) => globalThis.queueMicrotask(() => globalThis.queueMicrotask(resolve)))
    );
    if (!startedRequest) {
      const startTime = await page.evaluate(() => Date.now());
      const deadlineTime = startTime + maxBudgetMs;
      let currentTime = startTime;
      while (!startedRequest && currentTime < deadlineTime) {
        const nextTime = Math.min(deadlineTime, currentTime + tickMs);
        if (!paused) {
          try {
            await page.clock.pauseAt(nextTime);
            paused = true;
            currentTime = nextTime;
          } catch (error) {
            if (!/Cannot fast-forward to the past/i.test(String(error))) throw error;
            currentTime = await page.evaluate(() => Date.now());
            continue;
          }
        } else {
          await page.clock.fastForward(nextTime - currentTime);
          currentTime = nextTime;
        }
        await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
        if (startedRequest) break;
      }
      if (!startedRequest && paused) {
        startedRequest = await page.waitForRequest(isMatch, { timeout: 150 }).catch(() => null);
      }
    }
    assert.ok(startedRequest, `Expected /v1/estimate to start within ${maxBudgetMs}ms of fake time`);
    if (paused) {
      await page.clock.resume();
      paused = false;
    }
    const settled = await response;
    await settled.finished();
    return startedRequest;
  } finally {
    if (paused) await page.clock.resume().catch(() => undefined);
    page.off("request", onRequest);
  }
}

async function setupHarness(t, schemas) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const descriptions = Object.fromEntries(
    Object.entries(schemas).map(([op, properties]) => [
      op,
      {
        summary: "Fixture operation",
        certification: "Tested",
        command: "fixture",
        op,
        kind: "job",
        // microarray has no download option since #2609.
        params: {
          properties: { ...properties, network: text, ...(op === "microarray/make" ? {} : { download: toggle }) },
        },
      },
    ])
  );
  const openPage = async ({ installClock = false } = {}) => {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    try {
      if (installClock) await page.clock.install();
      await page.route("**/v1/ops", (route) => route.fulfill({ json: { ops: Object.values(descriptions) } }));
      await page.route("**/v1/ops/**", (route) =>
        route.fulfill({ json: descriptions[new URL(route.request().url()).pathname.slice(8)] })
      );
      await page.route("**/v1/system", (route) =>
        route.fulfill({ json: { architecture: "x86_64", gpu: "none", logical_cpus: 4, memory_bytes: null } })
      );
      await page.route("**/v1/estimate", (route) =>
        route.fulfill({
          json: {
            ready: true,
            diagnostics: [],
            steps: [],
            uncertainty: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
          },
        })
      );
      const go = async (slug) => {
        await page.goto(`${url}${toolTaskHref(slug)}`);
        await page.getByRole("region", { name: "Input compatibility" }).waitFor();
      };
      return { page, go, url };
    } catch (error) {
      await page.close().catch(() => undefined);
      throw error;
    }
  };
  const withPage = async (fn, options = {}) => {
    const handle = await openPage(options);
    try {
      return await fn(handle);
    } finally {
      await handle.page.close();
    }
  };
  return { url, openPage, withPage };
}

async function setup(t, schemas, options = {}) {
  const { openPage } = await setupHarness(t, schemas);
  return openPage(options);
}

test("#2009: paired reads and caller modes check the actual offline request", { timeout: 45_000 }, async (t) => {
  const evidence = enumField("none", "gvcf");
  const { withPage } = await setupHarness(t, {
    "reads/align": { r1: path, r2: path, ref: path, format: enumField("BAM", "CRAM") },
    "reads/realign": { input: path, ref: path, dry_run: toggle, format: enumField("BAM", "CRAM") },
    "call/all": { input: path, types: { ...text, default: "snp,indel" }, reference_evidence: evidence },
    "call/small": {
      caller: text,
      model: text,
      input: path,
      region: text,
      reference_evidence: evidence,
      model_type: enumField("WGS", "PACBIO"),
      gpu: toggle,
      dry_run: toggle,
    },
  });
  await runConcurrent([
    withPage(
      async ({ page, go }) => {
        await go("align");
        await chooseRadio(page, "Paired-end");
        await page.getByRole("button", { name: "Check inputs" }).click();
        await page.getByText("Choose the matching Read 2.", { exact: true }).waitFor();
        await page.locator("#tool-field-r1").fill("/allowed/sample_R1.fq.gz");
        const mate = await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-r2").fill("/allowed/sample_R2.fq.gz"),
          (request) => request.postDataJSON()?.params?.r2 === "/allowed/sample_R2.fq.gz"
        );
        assert.equal(mate.postDataJSON().params.network, "off");
        await go("realign");
        assert.ok(await page.getByRole("button", { name: "Dry run" }).isDisabled());
      },
      { installClock: true }
    ),
    withPage(
      async ({ page, go }) => {
        for (const slug of ["call-variants", "deepvariant"]) {
          await go(slug);
          await chooseRadio(page, /gVCF/);
          const request = await triggerDebouncedEstimate(
            page,
            () => page.locator("#tool-field-input").fill("/allowed/sample.bam"),
            (item) => item.postDataJSON()?.params?.reference_evidence === "gvcf"
          );
          assert.equal(request.postDataJSON().params.download, false);
          assert.match(await page.getByRole("region", { name: "Input compatibility" }).innerText(), /BAM.*CRAM/);
        }
      },
      { installClock: true }
    ),
    withPage(
      async ({ page, go }) => {
        for (const slug of ["gatk", "clair3"]) {
          await go(slug);
          await chooseRadio(page, /gVCF/);
          const request = await triggerDebouncedEstimate(
            page,
            () => page.locator("#tool-field-input").fill("/allowed/sample.bam"),
            (item) => item.postDataJSON()?.params?.reference_evidence === "gvcf"
          );
          assert.equal(request.postDataJSON().params.download, false);
          assert.match(await page.getByRole("region", { name: "Input compatibility" }).innerText(), /BAM.*CRAM/);
        }
        await assertMainFits(page);
      },
      { installClock: true }
    ),
  ]);
});

test("#2009: ordered scores, explicit builds and offline diagnostics are visible", { timeout: 45_000 }, async (t) => {
  const { withPage } = await setupHarness(t, {
    "annotate/chain": { vcf_input: path, annotations: text },
    "health/pgs": {
      input: path,
      trait: text,
      pgs_id: text,
      pgs_ids: { type: "array", items: text },
      scoring_file: path,
      build: enumField("GRCh37", "GRCh38"),
    },
    "annotate/vep": {
      input: path,
      engine: enumField("ensembl", "vep-rs"),
      format: enumField("vcf", "tab", "json"),
      vep_assembly: enumField("GRCh38"),
    },
    "vcf/trio": { proband: path, mother: path, father: path, mode: enumField("denovo", "all"), region: text },
    "microarray/make": { input: path, formats: text, assume_hom_ref: toggle, aadr_sample_id: text },
  });
  await runConcurrent([
    withPage(async ({ page, go }) => {
      await go("scores");
      await page.getByRole("checkbox", { name: /gnomAD/ }).check();
      await page.getByRole("checkbox", { name: /REVEL/ }).check();
      await page.getByRole("button", { name: "Move REVEL earlier" }).click();
      assert.match(
        await page.getByRole("list", { name: "Processing order" }).getByRole("listitem").first().innerText(),
        /REVEL/
      );
      await go("pgs");
      await chooseRadio(page, "Multiple Catalog IDs");
      await page.locator("#tool-field-pgs_ids").fill("PGS000018\nPGS000002");
      await page.getByRole("button", { name: "Move PGS000002 earlier" }).click();
      assert.equal(await page.locator("#tool-field-pgs_ids").inputValue(), "PGS000002\nPGS000018");
      await chooseRadio(page, "Custom file");
      assert.ok(await page.locator("#tool-field-scoring_file").isVisible());
      assert.equal(await page.getByRole("list", { name: "Processing order" }).count(), 0);
      await page.locator("#tool-field-scoring_file").fill("https://example.invalid/score.tsv");
      await page.getByRole("button", { name: "Check inputs" }).click();
      await page.getByText("Enter a full file or folder path, not a URL.", { exact: true }).first().waitFor();
      await page.locator("#tool-field-scoring_file").fill("/allowed/link/../score.tsv");
      await page.getByRole("button", { name: "Check inputs" }).click();
      await page.getByText("Use the file's direct path, without `..`.", { exact: true }).first().waitFor();
    }),
    withPage(async ({ page, go }) => {
      await go("vep");
      await chooseRadio(page, "vep-rs");
      await chooseRadio(page, "Table");
      assert.match(await page.getByRole("region", { name: "Input compatibility" }).innerText(), /GRCh38/);
      await go("trio");
      await chooseRadio(page, "New in the child");
      await page.getByRole("button", { name: "Check inputs" }).click();
      await page.getByText("Choose the mother’s file.", { exact: true }).first().waitFor();
    }),
    withPage(
      async ({ page, go }) => {
        await go("microarray");
        assert.ok(await page.getByRole("checkbox", { name: /Assume unreported sites/ }).isVisible());
        const formats = page.getByRole("group", { name: "Which files" });
        assert.equal(await formats.getByRole("checkbox").count(), 34);
        assert.equal(await formats.getByRole("checkbox", { checked: true }).count(), 3);
        await formats.getByRole("button", { name: "Select all" }).click();
        assert.equal(await formats.getByRole("checkbox", { checked: true }).count(), 31);
        assert.equal(await formats.getByRole("checkbox", { name: "AADR · HOv1", exact: true }).isDisabled(), true); // locator-guard: dynamic — runtime DNA-test format label
        assert.equal(await formats.getByRole("checkbox", { name: "AADR · 1240K", exact: true }).isDisabled(), true); // locator-guard: dynamic — runtime DNA-test format label
        assert.equal(await formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }).isDisabled(), true); // locator-guard: dynamic — runtime DNA-test format label
        let aadrState = "installed";
        await page.route("**/api/next/references", (route) =>
          route.fulfill({
            json: {
              status: {
                referenceLibrary: { path: "/fixtures/ref", exists: true },
                referenceGenomeLibrary: { available: true },
                genomes: [],
                annotations: {},
                managedResources: {
                  hg38: { "microarray-targets": "installed" },
                  hg19: { "microarray-targets": "installed" },
                  shared: { aadr: aadrState },
                },
                vepCache: { versions: [] },
              },
              listing: { genomes: [] },
              removalAllowed: false,
              downloadsAvailable: true,
            },
          })
        );
        await go("microarray");
        await formats.getByRole("button", { name: "Select recommended" }).click();
        assert.equal(await formats.getByRole("checkbox", { checked: true }).count(), 3);
        await formats.getByRole("button", { name: "Select none" }).click();
        assert.equal(await formats.getByRole("checkbox", { checked: true }).count(), 0);
        await formats.getByRole("checkbox", { name: "AncestryDNA · v2cd", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
        await formats.getByRole("checkbox", { name: "AADR · 1240K", exact: true }).check(); // locator-guard: dynamic — runtime DNA-test format label
        const microEstimate = await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-input").fill("/allowed/sample.bam"),
          (item) => item.postDataJSON()?.params?.formats === "ancestry_v2cd,aadr_1240k"
        );
        assert.equal("download" in microEstimate.postDataJSON().params, false); // #2609

        // Invalid AADR sample label blocks estimates and submission with the shared inline rule, and valid labels are trimmed.
        const invalidSampleEstimates = [];
        await page.route("**/v1/estimate", (route) => {
          const body = route.request().postDataJSON();
          if (body?.params?.aadr_sample_id === "research 01") invalidSampleEstimates.push(body);
          return route.fulfill({
            json: {
              ready: true,
              diagnostics: [],
              steps: [],
              uncertainty: [],
              output_bytes: null,
              temp_bytes: null,
              memory_bytes: null,
              download_bytes: null,
            },
          });
        });
        await page.getByText("More options", { exact: true }).click();
        const sampleField = page.locator("#tool-field-aadr_sample_id");
        const checkButton = page.getByRole("button", { name: /^(Check inputs|Recheck)$/ });
        const start = page.getByRole("button", { name: "Make microarray files" });
        await sampleField.fill("research 01");
        await checkButton.click();
        await page
          .getByText(/1–39 ASCII letters, digits, dots, underscores, or hyphens/)
          .first()
          .waitFor();
        assert.equal(await start.isDisabled(), true);
        assert.equal(invalidSampleEstimates.length, 0);

        const trimmedSampleEstimate = await triggerDebouncedEstimate(
          page,
          () => sampleField.fill(" research_01 "),
          (item) => item.postDataJSON()?.params?.aadr_sample_id === "research_01"
        );
        assert.equal(trimmedSampleEstimate.postDataJSON().params.aadr_sample_id, "research_01");

        // Typing unavailable AADR 2M under Other format IDs cannot bypass the resource gate into estimates or submission.
        aadrState = "missing";
        await go("microarray");
        await page.locator("#tool-field-input").fill("/allowed/sample.bam");
        const aadr2mEstimates = [];
        await page.route("**/v1/estimate", (route) => {
          const body = route.request().postDataJSON();
          if (/aadr[_-]2m/i.test(String(body?.params?.formats ?? ""))) aadr2mEstimates.push(body);
          return route.fulfill({
            json: {
              ready: true,
              diagnostics: [],
              steps: [],
              uncertainty: [],
              output_bytes: null,
              temp_bytes: null,
              memory_bytes: null,
              download_bytes: null,
            },
          });
        });
        await formats.getByText("Other format IDs", { exact: true }).click();
        const customFormats = formats.locator("#tool-field-formats-custom");
        await customFormats.fill("23andme_v5,aadr_2m");
        await checkButton.click();
        await page
          .getByText(/Needs the AADR SNP panels/)
          .first()
          .waitFor();
        assert.equal(await start.isDisabled(), true);
        assert.equal(aadr2mEstimates.length, 0);

        await customFormats.fill("AADR-2M");
        await checkButton.click();
        await page
          .getByText(/Needs the AADR SNP panels/)
          .first()
          .waitFor();
        assert.equal(aadr2mEstimates.length, 0);

        // Completing a background data/get (aadr) install via JobsStore refreshes ToolForm's shared resources and unlocks AADR 2M.
        aadrState = "installed";
        let jobsPolls = 0;
        await page.route(/\/(?:v1|api\/next)\/jobs(?:\?.*)?$/, (route) => {
          jobsPolls += 1;
          return route.fulfill({
            json: {
              jobs: [
                {
                  id: "aadr-bg-install",
                  op: "data/get",
                  lane: "download",
                  status: "succeeded",
                  created: "2026-01-01",
                  finished: "2026-01-01T00:01:00Z",
                },
              ],
            },
          });
        });
        await advancePoll(
          page,
          () => jobsPolls,
          (response) => {
            const pathname = new URL(response.url()).pathname;
            return (pathname === "/v1/jobs" || pathname === "/api/next/jobs") && response.request().method() === "GET";
          },
          5_000
        );
        await formats
          .getByRole("checkbox", {
            name: "AADR · 2M", // locator-guard: dynamic — runtime DNA-test format label
            exact: true,
          })
          .and(page.locator(":enabled"))
          .waitFor({ timeout: 12_000 });
        await start.and(page.locator(":enabled")).waitFor({ timeout: 12_000 });

        // Submitting valid formats locks the form while preserving checked state on the matrix.
        await formats.getByRole("button", { name: "Select recommended" }).click();
        await checkButton.click();
        await start.and(page.locator(":enabled")).waitFor();
        await page.route("**/v1/ops/microarray/make", async (route) => {
          if (route.request().method() === "POST") {
            return route.fulfill({ status: 202, json: { id: "tool-microarray-job" } });
          }
          return route.fallback();
        });
        await page.route("**/v1/jobs/tool-microarray-job*", (route) =>
          route.fulfill({ json: { id: "tool-microarray-job", op: "microarray/make", status: "running" } })
        );
        await start.click();
        await formats
          .getByRole("checkbox", {
            name: "CombinedKit v5", // locator-guard: dynamic — runtime DNA-test format label
            exact: true,
          })
          .and(page.locator(":disabled"))
          .waitFor();
        assert.equal(await formats.getByRole("checkbox", { checked: true }).count(), 3);
        assert.equal(await formats.getByRole("checkbox", { name: "AADR · 2M", exact: true }).isChecked(), false); // locator-guard: dynamic — runtime DNA-test format label
      },
      { installClock: true }
    ),
  ]);
});

test(
  "#2009: saved recipes show typed facts and only search a manifest-indexed variant table",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await setup(t, {
      "reads/align": { r1: path },
      "vcf/export": { vcf_input: path },
      "report/make": { input: path },
    });
    const jobs = {
      alignment: { op: "reads/align", result: { metrics: { records: 12, mapped_records: "90" } } },
      table: {
        op: "vcf/export",
        result: { metrics: { rows: 4 }, outputs: [{ path: "/fixture/file.tsv", role: "variant_table" }] },
      },
      report: {
        op: "report/make",
        result: { metrics: { findings: 0 }, outputs: [{ path: "/fixture/report.json", role: "report_json" }] },
      },
    };
    await page.route(/\/(?:v1|api\/next)\/jobs\/(alignment|table|report)$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      return route.fulfill({ json: { id, status: "succeeded", ...jobs[id] } });
    });
    await page.route("**/v1/jobs/report/report?*", (route) =>
      route.fulfill({
        json: { sections: { clinvar: { status: "available", summary: "Evidence recorded" } } },
      })
    );
    await page.goto(`${url}/next/task/align?tool=align&receipt=alignment`);
    const outcome = page.getByRole("region", { name: "Recorded outcome" });
    await outcome.getByText("12", { exact: true }).waitFor();
    assert.equal(await outcome.getByText("Mapped records").count(), 0);
    // #2907 D5: one success indicator, still inside the live status region.
    const receipt = page.getByRole("region", { name: "Job receipt", exact: true });
    assert.equal(await receipt.getByRole("heading", { name: "Job receipt", exact: true }).count(), 1);
    assert.equal(await receipt.getByRole("status").innerText(), "Succeeded");
    assert.equal(await receipt.getByText("Succeeded", { exact: true }).count(), 1);
    assert.equal(await receipt.getByText("Result saved", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 D5 removed duplicate label regression
    await page.goto(`${url}/next/task/align?tool=align&receipt=report`);
    await page
      .getByRole("alert")
      .getByText(/belongs to another operation/)
      .waitFor();
    await page.goto(`${url}/next/task/annotate?tool=variant-table&receipt=table`);
    await page.getByText(/did not save a search index/).waitFor();
    assert.equal(await page.getByRole("region", { name: "Search saved variants" }).count(), 0);
    await page.goto(`${url}/next/task/personal-report?receipt=report`);
    await page.getByRole("button", { name: /Evidence recorded/ }).waitFor();
  }
);

test(
  "#2009: Quality, Files, Extract and Lineage recipes share compact modes and read recorded outcomes",
  {
    timeout: 45_000,
  },
  async (t) => {
    const { withPage } = await setupHarness(t, {
      "qc/contamination": { input: path, sites: enumField("100k", "10k") },
      "reads/convert": {
        input: path,
        to: enumField("cram", "bam", "fastq", "ubam"),
        cram_version: enumField("3.0", "3.1"),
      },
      "consensus/mt": { input: path },
      "call/mt": { input: path },
      "lineage/y-str": { input: path },
      inspect: { input: path },
    });
    const outcomes = {
      ystr: {
        op: "lineage/y-str",
        result: {
          details: {
            calls: [{ marker: "DYS393", value: 12, status: "called", support: 4, value_verified: false }],
          },
        },
      },
      chromosomes: {
        op: "inspect",
        result: {
          details: {
            chromosomes: [
              { "Seq Name": "chr1", "Map ARD": "2", "# Segs Map": "4", "Breadth Coverage": "30%" },
              { "Seq Name": "chr2", "Map ARD": "0", "# Segs Map": "0", "Breadth Coverage": "" },
            ],
          },
        },
      },
    };
    await runConcurrent([
      withPage(
        async ({ page, go }) => {
          await go("contamination");
          await chooseRadio(page, "10k");
          const request = await triggerDebouncedEstimate(
            page,
            () => page.locator("#tool-field-input").fill("/allowed/reads.bam"),
            (item) => item.postDataJSON()?.params?.sites === "10k"
          );
          assert.equal(request.postDataJSON().params.network, "off");
          await go("convert-format");
          await chooseRadio(page, "CRAM");
          await chooseRadio(page, "3.1");
          await chooseRadio(page, "BAM");
          assert.equal(await page.getByRole("radio", { name: "3.1" }).count(), 0);
          await go("mtdna");
          await chooseRadio(page, "Call mitochondrial variants");
          await page.waitForURL(/op=call%2Fmt/);
        },
        { installClock: true }
      ),
      withPage(async ({ page, url }) => {
        await page.route(/\/v1\/jobs\/(ystr|chromosomes)$/, (route) => {
          const id = new URL(route.request().url()).pathname.split("/").at(-1);
          return route.fulfill({ json: { id, status: "succeeded", ...outcomes[id] } });
        });
        await page.goto(`${url}/next/task/haplogroups?tool=y-str&receipt=ystr`);
        const marker = page.getByRole("row", { name: /DYS393/ });
        await marker.getByText("Repeat convention not verified").waitFor();
        await page.goto(`${url}/next/task/check?receipt=chromosomes`);
        const chromosome = page.getByRole("row", { name: /chr2/ });
        await chromosome.getByText("Not measured").waitFor();
        assert.match(await chromosome.innerText(), /0×/);
      }),
    ]);
  }
);

test("#2181: saved extraction and caller jobs reopen their own recipes", { timeout: 55_000 }, async (t) => {
  const { withPage } = await setupHarness(t, {
    "reads/extract": { input: path, region: text, t2t: toggle },
    "call/small": { input: path, caller: { ...text, default: "bcftools" }, dry_run: toggle },
  });
  const targets = [
    { id: "migrated-yfull", op: "reads/extract", selector: "ymt", tool: "yfull", inputParam: "region", guided: true },
    {
      id: "migrated-deepvariant",
      op: "call/small",
      selector: "deepvariant",
      tool: "deepvariant",
      inputParam: "caller",
      guided: false,
    },
  ];
  const jobs = targets.map(({ id, op, selector }) => ({
    id,
    op,
    recipe_selector: selector,
    status: "succeeded",
    created: "2026-12-01T00:00:00Z",
    result: { outputs: [] },
  }));

  await runConcurrent(
    targets.map(({ id, op, selector, tool, inputParam, guided }) =>
      withPage(
        async ({ page, url }) => {
          await page.addInitScript(() => {
            globalThis.__GFC_API_TOKEN__ = "test-shell";
          });
          await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs } }));
          await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
          for (const job of jobs) {
            await page.route(`**/v1/jobs/${job.id}`, (route) => route.fulfill({ json: job }));
            await page.route(`**/api/next/jobs/${job.id}?*`, (route) => route.fulfill({ json: job }));
            await page.route(`**/api/next/jobs/${job.id}/outputs`, (route) => route.fulfill({ json: { files: [] } }));
            await page.route(`**/api/next/jobs/${job.id}/log*`, (route) =>
              route.fulfill({ contentType: "text/plain", body: "" })
            );
          }

          await page.goto(`${url}/next/jobs/${id}`);
          const newRun = page.getByRole("link", { name: "Set up a new run", exact: true });
          const savedResult = page.getByRole("link", { name: "Open saved tool result", exact: true });
          await newRun.waitFor();
          assert.equal(await newRun.getAttribute("href"), toolTaskHref(tool, { op }));
          assert.equal(await savedResult.getAttribute("href"), toolTaskHref(tool, { op, receipt: id }));
          await newRun.click();
          const input = guided
            ? page.getByRole("textbox", { name: "Source file", exact: true })
            : page.locator("#tool-field-input");
          const estimate = await triggerDebouncedEstimate(
            page,
            () => input.fill("/allowed/sample.bam"),
            (request) => request.postDataJSON()?.op === op
          );
          assert.equal(estimate.postDataJSON().params[inputParam], selector);
        },
        { installClock: true }
      )
    )
  );
});

test("#2181: literal-only custom extraction sends only literal_region to estimate", { timeout: 45_000 }, async (t) => {
  const { page, go } = await setup(
    t,
    {
      "reads/extract": {
        input: path,
        region: text,
        literal_region: text,
        gene: text,
      },
    },
    { installClock: true }
  );
  await go("region");
  await page.locator("#tool-field-input").fill("/allowed/sample.bam");
  await page.getByText("All options", { exact: true }).click();
  const estimate = await triggerDebouncedEstimate(
    page,
    () => page.locator("#tool-field-literal_region").fill("unmapped"),
    (request) =>
      request.postDataJSON()?.op === "reads/extract" && request.postDataJSON()?.params?.literal_region === "unmapped"
  );
  const body = estimate.postDataJSON();
  assert.equal(body.params.literal_region, "unmapped");
  assert.equal(body.params.region, undefined);
  assert.equal(body.params.gene, undefined);
});

test(
  "#3036: switching to dense suffix array drops the minimap2 preset from the job",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await setup(t, {
      "ref/index": {
        ref: path,
        aligner: { ...enumField("bwa", "bwa-mem2", "minimap2"), default: "bwa" },
        preset: enumField("map-ont", "map-pb", "map-hifi"),
        dense_sa: toggle,
      },
    });
    await page.goto(`${url}${toolTaskHref("sort-index", { op: "ref/index" })}`);
    await page.locator("#tool-field-ref").fill("/allowed/reference.fa");
    await page.getByText("All options", { exact: true }).click();
    await page.locator("#tool-field-aligner").selectOption("minimap2");
    await page.locator("#tool-field-preset").selectOption("map-ont");
    await page.locator("#tool-field-dense_sa").selectOption("true");

    const submitted = page.waitForRequest(
      (request) => new URL(request.url()).pathname === "/v1/ops/ref/index" && request.method() === "POST"
    );
    await page.getByRole("button", { name: "Dense suffix-array index", exact: true }).click();
    const body = (await submitted).postDataJSON();
    assert.equal(body.dense_sa, true);
    assert.equal(body.aligner, undefined);
    assert.equal(body.preset, undefined);
    assert.equal(await page.locator("#tool-field-preset").count(), 0);
  }
);

test(
  "#3036: switching aligners omits the preset without clearing the minimap2 choice",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await setup(
      t,
      {
        "ref/index": {
          ref: path,
          aligner: { ...enumField("bwa", "bwa-mem2", "minimap2"), default: "bwa" },
          preset: enumField("map-ont", "map-pb", "map-hifi"),
        },
      },
      { installClock: true }
    );
    await page.goto(`${url}${toolTaskHref("sort-index", { op: "ref/index" })}`);
    await page.locator("#tool-field-ref").fill("/allowed/reference.fa");
    await page.getByText("All options", { exact: true }).click();
    const aligner = page.locator("#tool-field-aligner");
    const preset = page.getByRole("combobox", { name: "Long-read index preset", exact: true });
    await aligner.selectOption("minimap2");
    await preset.selectOption("map-ont");

    const estimate = await triggerDebouncedEstimate(
      page,
      () => aligner.selectOption("bwa-mem2"),
      (request) => request.postDataJSON()?.params?.aligner === "bwa-mem2"
    );
    assert.equal(estimate.postDataJSON().params.preset, undefined);
    assert.equal(await preset.count(), 0);
    await aligner.selectOption("minimap2");
    assert.equal(await preset.inputValue(), "map-ont");
  }
);

test("#2181: live receipts preserve selectors without a dedicated tool slug", { timeout: 60_000 }, async (t) => {
  const { withPage } = await setupHarness(t, {
    "qc/vcf": {
      vcf_input: path,
      engine: { ...enumField("bcftools", "variantqc", "granite"), default: "bcftools" },
      pedigree: path,
      samples: text,
      trio_errors: toggle,
      outdir: path,
    },
    "call/small": {
      input: path,
      caller: { ...enumField("bcftools", "deepvariant", "clair3", "gatk", "freebayes"), default: "bcftools" },
      variants: { ...enumField("snp", "indel"), default: "snp" },
      region: text,
      reference_evidence: enumField("none", "gvcf"),
    },
  });

  async function mountLiveJobRoutes(page) {
    const liveJobs = new Map();
    await page.route("**/v1/ops/**", async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      const op = new URL(request.url()).pathname.slice(8);
      const params = request.postDataJSON() ?? {};
      const id = op === "qc/vcf" ? "live-granite" : "live-indel";
      const selector = op === "qc/vcf" ? params.engine : params.variants;
      liveJobs.set(id, {
        id,
        op,
        status: "succeeded",
        recipe_selector: selector,
        created: "2026-12-01T00:00:00Z",
        finished: "2026-12-01T00:00:01Z",
        result: { outputs: [] },
      });
      return route.fulfill({ json: { id } });
    });
    await page.route("**/v1/jobs?*", (route) => route.fulfill({ json: { jobs: [...liveJobs.values()] } }));
    await page.route("**/v1/jobs/*/log*", (route) => route.fulfill({ contentType: "text/plain", body: "" }));
    await page.route("**/v1/jobs/*/outputs", (route) => route.fulfill({ json: { files: [] } }));
    await page.route(/\/v1\/jobs\/live-(granite|indel)$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      return route.fulfill({ json: liveJobs.get(id) });
    });
  }

  await runConcurrent([
    // 1. Granite VCF quality check: live run -> View result -> Back to tool options preserves engine=granite.
    withPage(
      async ({ page, go }) => {
        await mountLiveJobRoutes(page);
        await go("vcf-quality");
        await chooseRadio(page, "Granite QC");
        await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-vcf_input").fill("/allowed/sample.vcf.gz"),
          (request) => request.postDataJSON()?.op === "qc/vcf" && request.postDataJSON()?.params?.engine === "granite"
        );
        await page.getByRole("button", { name: "Summarize VCF quality" }).click();
        const graniteResult = page.getByRole("link", { name: "View result", exact: true });
        await graniteResult.waitFor();
        assert.equal(
          await graniteResult.getAttribute("href"),
          toolTaskHref("vcf-quality", { op: "qc/vcf", selector: "granite", receipt: "live-granite" })
        );
        await graniteResult.click();
        const backFromGranite = page.getByRole("link", { name: "Back to task options", exact: true });
        await backFromGranite.waitFor();
        await backFromGranite.click();
        await page.getByRole("region", { name: "Input compatibility" }).waitFor();
        assert.ok(await page.getByRole("radio", { name: "Granite QC", exact: true }).isChecked());
        const reopenedGranite = await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-vcf_input").fill("/allowed/sample.vcf.gz"),
          (request) => request.postDataJSON()?.op === "qc/vcf"
        );
        assert.equal(reopenedGranite.postDataJSON().params.engine, "granite");
      },
      { installClock: true }
    ),
    // 2. bcftools indel calling: live run -> View result -> Back to task options preserves variants=indel.
    withPage(
      async ({ page, go }) => {
        await mountLiveJobRoutes(page);
        await go("call-variants");
        await chooseRadio(page, "Indels");
        await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-input").fill("/allowed/sample.bam"),
          (request) =>
            request.postDataJSON()?.op === "call/small" && request.postDataJSON()?.params?.variants === "indel"
        );
        await page.getByRole("button", { name: "Variant calling" }).click();
        const indelResult = page.getByRole("link", { name: "View result", exact: true });
        await indelResult.waitFor();
        assert.equal(
          await indelResult.getAttribute("href"),
          toolTaskHref("call-variants", { op: "call/small", selector: "indel", receipt: "live-indel" })
        );
        await indelResult.click();
        const backFromIndel = page.getByRole("link", { name: "Back to task options", exact: true });
        await backFromIndel.waitFor();
        await backFromIndel.click();
        await page.getByRole("region", { name: "Input compatibility" }).waitFor();
        assert.ok(await page.getByRole("radio", { name: "Indels", exact: true }).isChecked());
        const reopenedIndel = await triggerDebouncedEstimate(
          page,
          () => page.locator("#tool-field-input").fill("/allowed/sample.bam"),
          (request) => request.postDataJSON()?.op === "call/small"
        );
        assert.equal(reopenedIndel.postDataJSON().params.variants, "indel");
      },
      { installClock: true }
    ),
  ]);
});

for (const [status, label] of [
  ["running", "Running"],
  ["interrupted", "Interrupted"],
  ["failed", "Failed"],
]) {
  test(`#2907 D5: JobReceipt preserves ${status} announcements`, { timeout: 45_000 }, async (t) => {
    const { page, url } = await setup(t, { "reads/align": { r1: path } });
    await page.route(/\/(?:v1|api\/next)\/jobs\/receipt-state(?:\?.*)?$/, (route) =>
      route.fulfill({ json: { id: "receipt-state", op: "reads/align", status } })
    );
    await page.goto(`${url}/next/task/align?tool=align&receipt=receipt-state`);
    const receipt = page.getByRole("region", { name: "Job receipt", exact: true });
    // The same region first says that the status is being read.
    await receipt.getByRole("status").filter({ hasText: label }).waitFor();
    // #2907 D5: removing the success heading must not hide other states.
    assert.equal(await receipt.getByRole("status").innerText(), label);
    assert.equal(await receipt.getByRole("heading", { name: "Job receipt", exact: true }).count(), 1);
    assert.equal(await receipt.getByText("Result saved", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 D5 removed duplicate label regression
    assert.equal(await receipt.getByRole("link", { name: "View job", exact: true }).count(), 1);
  });
}
