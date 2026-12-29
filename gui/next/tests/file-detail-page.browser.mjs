import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "a".repeat(32);
const cramId = "1".repeat(64);
const rawId = "2".repeat(64);
const fastqR1Id = "3".repeat(64);
const fastqR2Id = "4".repeat(64);
const vcfId = "5".repeat(64);
const cfastaId = "6".repeat(64);
const unassignedR1Id = "7".repeat(64);
const assignedSameFolderR2Id = "8".repeat(64);

const cramPath = "/fixture/mina/mina_30x.cram";
const rawPath = "/fixture/mina/mina_23andme_v5.zip";
const fastqR1Path = "/fixture/mina/mina_R1.fastq.gz";
const fastqR2Path = "/fixture/mina/mina_R2.fastq.gz";
const vcfPath = "/fixture/mina/mina.vcf.gz";
const cfastaPath = "/fixture/mina/mina.cfa.gz";
const unassignedR1Path = "/fixture/shared/stray_R1.fastq.gz";
const assignedSameFolderR2Path = "/fixture/shared/stray_R2.fastq.gz";

let sharedUrl;
let sharedBrowser;

async function waitForPostResponse(page, url, pathname, trigger) {
  const origin = new URL(url).origin;
  const response = page.waitForResponse((candidate) => {
    const parsed = new URL(candidate.url());
    return parsed.origin === origin && parsed.pathname === pathname && candidate.request().method() === "POST";
  });
  void response.catch(() => undefined);
  await trigger();
  const settled = await response;
  await settled.finished();
  return settled;
}

async function withFileDetailApp(
  {
    remote = false,
    useNamesInLinks = true,
    people,
    unassigned = () => [],
    getJobs = () => [],
    getSaved = () => [],
    onStart,
    onSourceLookup,
  },
  fn
) {
  const context = await sharedBrowser.newContext({ viewport: { width: 1440, height: 900 } });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    page = await context.newPage();
    page.setDefaultTimeout(15_000);
    await page.addInitScript(
      ({ names }) => {
        globalThis.__GFC_API_TOKEN__ = "test-file-detail";
        globalThis.localStorage.setItem("wgse-next-link-names", names ? "true" : "false");
      },
      { names: useNamesInLinks }
    );
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote,
          useNamesInLinks,
          network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    const fulfillLibrary = (route) =>
      route.fulfill({ json: { version: "v1", people: people(), unassigned: unassigned(), unlisted: [] } });
    await page.route("**/v1/library?include_unlisted=1", fulfillLibrary);
    await page.route("**/api/next/library", fulfillLibrary);
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({ json: { jobs: getJobs(), complete: true } })
    );
    await page.route("**/api/next/jobs/events*", (route) =>
      route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
    );
    await page.route("**/v1/jobs?source=*", (route) => {
      const source = new URL(route.request().url()).searchParams.get("source");
      onSourceLookup?.(source);
      const matches = getSaved().filter((item) => item.source === source);
      return route.fulfill({ json: { jobs: matches.map(({ summary }) => summary) } });
    });
    await page.route(/\/v1\/jobs\/(?!events$)[^/?]+$/, (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
      const saved = getSaved().find((item) => item.summary.id === id);
      if (saved) return route.fulfill({ json: { ...saved.summary, result: saved.result } });
      const live = getJobs().find((job) => job.id === id);
      if (live) return route.fulfill({ json: live });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
    });
    await page.route(/\/v1\/jobs\/[^/?]+\/events$/, (route) =>
      route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
    );
    await page.route("**/v1/estimate", (route) =>
      route.fulfill({
        status: 200,
        json: {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        },
      })
    );
    await page.route(/\/v1\/ops\/.+$/, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      const op = new URL(route.request().url()).pathname.replace(/^\/v1\/ops\//, "");
      const body = route.request().postDataJSON();
      const res = await onStart(op, body, route.request());
      return route.fulfill({ status: res.status ?? 202, json: res.json ?? res });
    });
    result = await fn(page, sharedUrl);
  } catch (error) {
    primaryError = error;
    hasPrimaryError = true;
  } finally {
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "File detail page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "File detail page teardown failed");
  }
  return result;
}

describe("file-detail-page", { concurrency: 2 }, () => {
  const previewCleanups = [];
  const browserCleanups = [];
  const suiteAbort = new AbortController();
  const previewScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      previewCleanups.push(cleanup);
    },
  };
  const browserScope = {
    signal: suiteAbort.signal,
    after(cleanup) {
      browserCleanups.push(cleanup);
    },
  };

  before(async (t) => {
    const onAbort = () => suiteAbort.abort();
    t.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const [previewResult, browserResult] = await Promise.allSettled([
        startPreview(previewScope),
        launchBrowser(browserScope),
      ]);
      if (previewResult.status === "rejected" || browserResult.status === "rejected") {
        const errors = [previewResult, browserResult]
          .filter((entry) => entry.status === "rejected")
          .map((entry) => entry.reason);
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "File detail suite setup failed");
      }
      sharedUrl = previewResult.value;
      sharedBrowser = browserResult.value;
    } finally {
      t.signal.removeEventListener("abort", onAbort);
    }
  });

  after(async () => {
    const errors = [];
    for (const cleanup of [...previewCleanups.splice(0), ...browserCleanups.splice(0)].reverse()) {
      try {
        await cleanup();
      } catch (error) {
        errors.push(error);
      }
    }
    sharedUrl = undefined;
    sharedBrowser = undefined;
    suiteAbort.abort();
    if (errors.length === 1) throw errors[0];
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "File detail suite teardown failed");
  });

  test(
    "#2751: File Detail pages cover RAW, CRAM (with Y qualifications & unverified-path filtering), paired R1/R2 FASTQ metrics/actions, VCF single progress bar & ts_tv=0, cFASTA, and unassigned isolation",
    { timeout: 60_000 },
    async () => {
      const cramInfoJobId = "11111111-1111-4111-8111-111111111111";
      const cramMtJobId = "22222222-2222-4222-8222-222222222222";
      const cramYForcedJobId = "22222222-3333-4333-8333-333333333333";
      const cramYHistoricJobId = "22222222-4444-4444-8444-444444444444";
      const staleUnverifiedPathJobId = "99999999-9999-4999-8999-999999999999";
      const activeCallJobId = "33333333-3333-4333-8333-333333333333";
      const started = [];

      let jobs = [
        {
          id: cramInfoJobId,
          op: "inspect",
          status: "succeeded",
          created: "2026-12-14T08:00:00Z",
          finished: "2026-12-14T08:00:02Z",
          inputs: { paths: [cramPath] },
        },
        {
          id: cramMtJobId,
          op: "lineage/mt",
          status: "succeeded",
          created: "2026-12-14T08:10:00Z",
          finished: "2026-12-14T08:10:05Z",
          inputs: { paths: [cramPath] },
        },
        {
          id: cramYForcedJobId,
          op: "lineage/y",
          status: "succeeded",
          created: "2026-12-14T08:12:00Z",
          finished: "2026-12-14T08:12:05Z",
          inputs: { paths: [cramPath] },
        },
        {
          id: cramYHistoricJobId,
          op: "lineage/y",
          status: "succeeded",
          created: "2026-12-13T08:12:00Z",
          finished: "2026-12-13T08:12:05Z",
          inputs: { paths: [cramPath] },
        },
        // Stale path-only succeeded job NOT verified by /v1/jobs?source= (simulates replaced file).
        {
          id: staleUnverifiedPathJobId,
          op: "report/make",
          status: "succeeded",
          created: "2026-12-01T08:00:00Z",
          finished: "2026-12-01T08:05:00Z",
          inputs: { paths: [cramPath] },
        },
        {
          id: activeCallJobId,
          op: "call/small",
          status: "running",
          created: "2026-12-14T09:00:00Z",
          started: "2026-12-14T09:00:01Z",
          inputs: { paths: [cramPath] },
          progress: { stage: "calling", fraction: 0.4, fraction_scope: "job" },
        },
      ];

      let saved = [
        {
          source: cramPath,
          summary: { id: cramInfoJobId, op: "inspect", status: "succeeded", finished: "2026-12-14T08:00:02Z" },
          result: {
            details: {
              file_origin: {
                lab: "Dante Labs",
                lab_source: "header",
                machine: "Illumina NovaSeq 6000",
                platform: "Illumina",
                aligner: "bwa-mem2 2.2.1",
                read_length: 150,
                paired: true,
              },
            },
          },
        },
        {
          source: cramPath,
          summary: { id: cramMtJobId, op: "lineage/mt", status: "succeeded", finished: "2026-12-14T08:10:05Z" },
          result: {
            metrics: { haplogroup: "H1a1", haplogroup_quality: 0.99 },
            outputs: [],
          },
        },
        {
          source: cramPath,
          summary: {
            id: cramYForcedJobId,
            op: "lineage/y",
            status: "succeeded",
            finished: "2026-12-14T08:12:05Z",
            y_sex_override: true,
          },
          result: {
            metrics: { haplogroup: "R-M269" },
            provenance: { params: { force: true } },
            outputs: [],
          },
        },
        {
          source: cramPath,
          summary: {
            id: cramYHistoricJobId,
            op: "lineage/y",
            status: "succeeded",
            finished: "2026-12-13T08:12:05Z",
          },
          result: {
            metrics: { haplogroup: "J-M172" },
            outputs: [],
          },
        },
      ];

      const people = () => [
        {
          id: personId,
          name: "Mina Chen",
          sex_evidence: { value: "Female", method: "read depth", confidence: "high", declared: false },
          files: [
            {
              id: cramId,
              name: "mina_30x.cram",
              location: cramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              ref: "hs38DH",
              depth: 31.2,
              sex_evidence: { value: "Female", method: "read depth", confidence: "high", declared: false },
              coverage: {
                job_id: "44444444-4444-4444-8444-444444444444",
                mean_depth: 31.2,
                mapped_pct: 99.1,
                sampled: false,
                chromosomes: [
                  { name: "chr1", mean_depth: 31.5, length: 248956422, covered_pct: 96.4 },
                  { name: "chr2", mean_depth: 31.0, length: 242193529, covered_pct: 97.1 },
                ],
              },
            },
            {
              id: rawId,
              name: "mina_23andme_v5.zip",
              location: rawPath,
              kind: "RAW",
              size_bytes: 7_200_000,
              status: "ready",
              build: "GRCh37",
              kit: "23andMe v5",
            },
            {
              id: fastqR1Id,
              name: "mina_R1.fastq.gz",
              location: fastqR1Path,
              kind: "FASTQ",
              size_bytes: 6_500_000_000,
              status: "ready",
            },
            {
              id: fastqR2Id,
              name: "mina_R2.fastq.gz",
              location: fastqR2Path,
              kind: "FASTQ",
              size_bytes: 6_600_000_000,
              status: "ready",
            },
            {
              id: vcfId,
              name: "mina.vcf.gz",
              location: vcfPath,
              kind: "VCF",
              size_bytes: 190_000_000,
              status: "ready",
              build: "GRCh38",
              caller: "DeepVariant 1.6",
            },
            {
              id: cfastaId,
              name: "mina.cfa.gz",
              location: cfastaPath,
              kind: "cFASTA",
              size_bytes: 950_000_000,
              status: "ready",
              build: "GRCh38",
            },
            // Assigned R2 sitting in the same folder as unassigned stray_R1.fastq.gz must NEVER pair with it.
            {
              id: assignedSameFolderR2Id,
              name: "stray_R2.fastq.gz",
              location: assignedSameFolderR2Path,
              kind: "FASTQ",
              size_bytes: 1_100_000_000,
              status: "ready",
            },
          ],
        },
      ];

      const unassigned = () => [
        {
          id: unassignedR1Id,
          name: "stray_R1.fastq.gz",
          location: unassignedR1Path,
          kind: "FASTQ",
          size_bytes: 1_200_000_000,
          status: "ready",
        },
      ];

      let vcfQcRunningId;
      await withFileDetailApp(
        {
          people,
          unassigned,
          getJobs: () => jobs,
          getSaved: () => saved,
          onStart: (op, body, request) => {
            const id = request.headers()["x-wgse-job-id"] || `job-${started.length + 1}`;
            started.push({ op, body, id });
            const finished = "2026-12-14T09:30:00Z";
            if (op === "qc/fastqc") {
              const res = {
                inputs: [
                  { path: fastqR1Path, role: "input" },
                  { path: fastqR2Path, role: "fastq_r2" },
                ],
                metrics: {
                  total_sequences: 1_250_000,
                  modules_pass: 9,
                  modules_warn: 2,
                  modules_fail: 0,
                  r2_total_sequences: 980_000,
                  r2_modules_pass: 10,
                  r2_modules_warn: 1,
                  r2_modules_fail: 0,
                },
                outputs: [{ path: "/fixture/mina/mina_R1_fastqc.html", role: "fastqc_html" }],
              };
              const summary = {
                id,
                op,
                status: "succeeded",
                finished,
                params: { input: fastqR1Path, r2: fastqR2Path },
              };
              jobs = [
                ...jobs,
                {
                  id,
                  op,
                  status: "succeeded",
                  created: finished,
                  finished,
                  inputs: { paths: [fastqR1Path, fastqR2Path] },
                },
              ];
              saved = [
                ...saved,
                { source: fastqR1Path, summary, result: res },
                { source: fastqR2Path, summary, result: res },
              ];
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            if (op === "qc/vcf") {
              vcfQcRunningId = id;
              jobs = [
                ...jobs,
                {
                  id,
                  op,
                  status: "running",
                  created: "2026-12-14T09:20:00Z",
                  started: "2026-12-14T09:20:01Z",
                  inputs: { paths: [vcfPath] },
                  progress: { stage: "vcf_stats", fraction: 0.6, fraction_scope: "job" },
                },
              ];
              return { status: 202, json: { id, op, status: "running" } };
            }
            if (op === "inspect") {
              const res = {
                metrics: {
                  contig_count: 25,
                  total_bases: 3_088_269_832,
                  build: "GRCh38",
                  inferred_sex: "Female",
                  index_state: "indexed",
                  integrity_issues: 0,
                },
                outputs: [],
              };
              jobs = [
                ...jobs,
                { id, op, status: "succeeded", created: finished, finished, inputs: { paths: [cfastaPath] } },
              ];
              saved = [
                ...saved,
                { source: cfastaPath, summary: { id, op, status: "succeeded", finished }, result: res },
              ];
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            return { status: 202, json: { id, op, status: "succeeded" } };
          },
        },
        async (page, url) => {
          // 1. Person page: NO standalone #person-microarray-stats or #person-file-origin, Coverage stays with clickable link.
          await page.goto(`${url}/next/people/${slugFor(personId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Mina Chen" }).waitFor(); // locator-guard: dynamic — fixture person name
          assert.equal(await page.locator("#person-microarray-stats").count(), 0);
          assert.equal(await page.locator("#person-file-origin").count(), 0);
          await page.locator("#person-coverage").waitFor();

          // 2. Click RAW microarray file -> opens File Detail page with Microarray stats card.
          await page.locator("a.file-title-link", { hasText: "mina_23andme_v5.zip" }).click();
          await page.getByRole("heading", { level: 1, name: "mina_23andme_v5.zip", exact: true }).waitFor(); // locator-guard: dynamic — fixture RAW filename
          await page.getByRole("region", { name: "Microarray stats", exact: true }).waitFor();
          assert.match(
            new URL(page.url()).pathname,
            /^\/next\/people\/mina-chen-[0-9a-z]+\/files\/mina-23andme-v5-zip-[0-9a-z]+$/
          );

          // Breadcrumb returns to Mina Chen.
          await page.locator("a.top-back").click();
          await page.getByRole("heading", { level: 1, name: "Mina Chen" }).waitFor(); // locator-guard: dynamic — fixture person name

          // 3. Click CRAM filename -> Coverage + File origin + Results & jobs (with Y forced/historic notices, and NO unverified stale path-only report!).
          await page.locator("a.file-title-link", { hasText: "mina_30x.cram" }).click();
          await page.getByRole("heading", { level: 1, name: "mina_30x.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture CRAM filename
          await page.locator("#person-coverage").waitFor();
          await page.locator("#person-file-origin").getByText("Dante Labs (from header)").waitFor();
          const resultsSection = page.locator("#file-results-jobs");
          await resultsSection.getByText("H1a1").waitFor(); // locator-guard: dynamic — fixture haplogroup
          await resultsSection.getByText("R-M269").waitFor(); // locator-guard: dynamic — fixture forced Y haplogroup
          await resultsSection.getByText("Run with Force (sex check overridden)").waitFor();
          const historicNotice = "Not meaningful: no Y chromosome detected (female, from read depth)";
          await resultsSection.getByText(historicNotice).waitFor();
          await resultsSection.getByText("Running", { exact: true }).waitFor();
          assert.equal(
            await resultsSection.locator(`a[href*="${staleUnverifiedPathJobId.slice(0, 8)}"]`).count(),
            0,
            "Unverified path-only succeeded job must never appear on File Detail page"
          );

          // Mobile 390px viewport fits cleanly with zero horizontal overflow.
          await assertMainFits(page);
          await page.setViewportSize({ width: 390, height: 844 });
          await assertMainFits(page);
          await page.setViewportSize({ width: 1440, height: 900 });

          // 4. Click paired FASTQ -> shows R1 metrics, then follow R2 link to verify R2 metrics, R2 transfer action, and canonical R1/R2 submission!
          await page.locator("a.top-back").click();
          await page.locator("a.file-title-link", { hasText: "mina_R1/R2.fastq.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "mina_R1/R2.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture paired FASTQ
          await page.getByText("mina_R1.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture mate 1
          await page.getByText("mina_R2.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture mate 2
          await page.locator("#person-file-origin").waitFor();
          const fastqcCard = page.locator("#file-fastq-qc");
          await waitForPostResponse(page, url, "/v1/ops/qc/fastqc", () =>
            fastqcCard.getByRole("button", { name: "Check read quality", exact: true }).click()
          );
          const fastqcStart = started.find((entry) => entry.op === "qc/fastqc");
          assert.ok(fastqcStart, "Expected qc/fastqc POST");
          assert.deepEqual(fastqcStart.body, { input: fastqR1Path, r2: fastqR2Path });
          await fastqcCard.getByText("1,250,000", { exact: true }).waitFor(); // locator-guard: dynamic — fixture R1 read count
          await fastqcCard.getByText("9 pass · 2 warn · 0 fail", { exact: true }).waitFor();
          await fastqcCard.getByRole("link", { name: "View report", exact: true }).waitFor();

          // Follow the R2 mate link -> R2's own metrics, R2 download button, and canonical R1/R2 order on Recalculate!
          await page.locator("a.mate-link", { hasText: "mina_R2.fastq.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "mina_R2.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture mate 2 heading
          await page.getByRole("button", { name: "Download: mina_R2.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture mate 2 filename
          await fastqcCard.getByText("980,000", { exact: true }).waitFor(); // locator-guard: dynamic — fixture R2 read count
          await fastqcCard.getByText("10 pass · 1 warn · 0 fail", { exact: true }).waitFor();
          assert.equal(await fastqcCard.getByText("1,250,000", { exact: true }).count(), 0); // locator-guard: dynamic — must not show R1 count on R2 page
          await waitForPostResponse(page, url, "/v1/ops/qc/fastqc", () =>
            fastqcCard.getByRole("button", { name: "Recalculate", exact: true }).click()
          );
          const fastqcR2Rerun = started.filter((entry) => entry.op === "qc/fastqc").at(-1);
          assert.deepEqual(fastqcR2Rerun.body, { input: fastqR1Path, r2: fastqR2Path });

          // 5. Click VCF filename -> running qc/vcf shows EXACTLY ONE visible progress bar, then completion displays ts_tv=0.00!
          await page.locator("a.top-back").click();
          await page.locator("a.file-title-link", { hasText: "mina.vcf.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "mina.vcf.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture VCF filename
          await page.locator("#person-file-origin").waitFor();
          const vcfCard = page.locator("#file-vcf-qc");
          await waitForPostResponse(page, url, "/v1/ops/qc/vcf", () =>
            vcfCard.getByRole("button", { name: "Check VCF stats", exact: true }).click()
          );
          const vcfStart = started.find((entry) => entry.op === "qc/vcf");
          assert.ok(vcfStart, "Expected qc/vcf POST");
          assert.deepEqual(vcfStart.body, { vcf_input: vcfPath, engine: "bcftools" });
          await vcfCard.getByText("Calculating… 60%", { exact: true }).waitFor();
          await resultsSection.getByText("Running", { exact: true }).waitFor();
          assert.equal(
            await page.locator("#main progress:visible").count(),
            1,
            "Running qc/vcf must render exactly one visible progress bar in main"
          );
          assert.equal(
            await page.locator(`nav a[href*="${vcfQcRunningId.slice(0, 8)}"]`).count(),
            0,
            "Sidebar must not duplicate the running qc/vcf progress bar claimed by the VCF quality card"
          );

          // Complete qc/vcf with ts_tv: 0 and verify 0.00 renders cleanly.
          const vcfFinished = "2026-12-14T09:31:00Z";
          const vcfRes = {
            metrics: { samples: 1, records: 4_850_000, snps: 4_100_000, indels: 750_000, ts_tv: 0 },
            outputs: [{ path: "/fixture/mina/mina_vcf_stats.txt", role: "vcf_stats" }],
          };
          jobs = jobs.map((job) =>
            job.id === vcfQcRunningId ? { ...job, status: "succeeded", finished: vcfFinished, result: vcfRes } : job
          );
          saved = [
            ...saved,
            {
              source: vcfPath,
              summary: { id: vcfQcRunningId, op: "qc/vcf", status: "succeeded", finished: vcfFinished },
              result: vcfRes,
            },
          ];
          await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
          await vcfCard.getByText("4,850,000", { exact: true }).waitFor(); // locator-guard: dynamic — fixture variant count
          await vcfCard.getByText("0.00", { exact: true }).waitFor(); // locator-guard: dynamic — fixture ts_tv=0
          await vcfCard.getByRole("link", { name: "View saved result", exact: true }).waitFor();

          // 6. Click cFASTA filename -> shows Consensus FASTA details (inspect) action!
          await page.locator("a.top-back").click();
          await page.locator("a.file-title-link", { hasText: "mina.cfa.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "mina.cfa.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture cFASTA filename
          const cfastaCard = page.locator("#file-cfasta-info");
          await waitForPostResponse(page, url, "/v1/ops/inspect", () =>
            cfastaCard.getByRole("button", { name: "Inspect file", exact: true }).click()
          );
          const cfastaStart = started.find((entry) => entry.op === "inspect");
          assert.ok(cfastaStart, "Expected inspect POST");
          assert.deepEqual(cfastaStart.body, { input: cfastaPath, detailed: false });
          await cfastaCard.getByText("25", { exact: true }).waitFor(); // locator-guard: dynamic — fixture contig count
          await cfastaCard.getByText("Female", { exact: true }).waitFor(); // locator-guard: dynamic — fixture sex

          // 7. Unassigned R1 from Library opens /next/files/<slug>, NEVER pairs with assigned R2 in the same folder!
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.locator("a.file-title-link", { hasText: "stray_R1.fastq.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "stray_R1.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture unassigned filename
          assert.match(new URL(page.url()).pathname, /^\/next\/files\/stray-r1-fastq-gz-[0-9a-z]+$/);
          assert.equal(await page.locator("a.top-back").getAttribute("href"), "/next/");
          assert.equal(
            await page.getByText("stray_R2.fastq.gz", { exact: true }).count(), // locator-guard: dynamic — assigned R2 must not pair with unassigned R1
            0
          );
        }
      );
    }
  );

  test(
    "#2751: privacy-off canonicalization strips names from URL & title; remote mode (both redacted and path-bearing guard) stays read-only with zero /v1/jobs?source= calls",
    { timeout: 60_000 },
    async () => {
      // A. Realistic redacted remote fixture (no location/path on files).
      const redactedLookups = [];
      const redactedPeople = () => [
        {
          id: personId,
          name: "Mina Private",
          files: [
            {
              id: vcfId,
              name: "Mina_Secret.vcf.gz",
              kind: "VCF",
              size_bytes: 190_000_000,
              status: "ready",
              build: "GRCh38",
            },
          ],
        },
      ];

      await withFileDetailApp(
        {
          remote: true,
          useNamesInLinks: false,
          people: redactedPeople,
          onSourceLookup: (src) => redactedLookups.push(src),
          onStart: () => {
            throw new Error("Remote mode must never launch jobs");
          },
        },
        async (page, url) => {
          const pSuf = slugFor(personId);
          const fSuf = slugFor(vcfId);
          await page.goto(`${url}/next/people/mina-private-${pSuf}/files/mina-secret-vcf-gz-${fSuf}`, {
            waitUntil: "domcontentloaded",
          });
          await page.getByRole("heading", { level: 1, name: "Mina_Secret.vcf.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename

          await page.waitForFunction(
            (expected) => globalThis.location.pathname === expected,
            `/next/people/${pSuf}/files/${fSuf}`
          );
          const title = await page.title();
          assert.equal(title, "File · WGS Extract");
          assert.equal(title.toLowerCase().includes("mina"), false);

          assert.equal(redactedLookups.length, 0);
          assert.equal(await page.getByRole("button", { name: "Inspect file" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Check VCF stats" }).count(), 0);
          assert.equal(await page.getByRole("link", { name: "Options…" }).count(), 0);
          await page
            .locator("#file-vcf-qc")
            .getByText("VCF quality checks are only available on the computer hosting your library.")
            .waitFor();

          await page.setViewportSize({ width: 390, height: 844 });
          await assertMainFits(page);
        }
      );

      // B. Defense-in-depth remote guard test:
      //    Includes a READY path-bearing candidate file + matching succeeded job + running non-card job (JobProgress),
      //    PLUS a separate needs_fix file, checking debounce settlement, zero /v1/jobs?source= calls, zero raw host paths
      //    in visible text OR [title] tooltips, and no local edit/reveal/launch controls (including inside overflow menus).
      const readyVcfId = "9".repeat(64);
      const readySecretPath = "/fixture/secret/host-only/Ready_Secret.vcf.gz";
      const secretPath = "/fixture/secret/host-only/Mina_Secret.vcf.gz";
      const guardLookups = [];
      const pathBearingPeople = () => [
        {
          id: personId,
          name: "Mina Private",
          files: [
            {
              id: readyVcfId,
              name: "Ready_Secret.vcf.gz",
              location: readySecretPath,
              kind: "VCF",
              size_bytes: 185_000_000,
              status: "ready",
              build: "GRCh38",
              active_job: "88888888-8888-4888-8888-888888888888",
            },
            {
              id: vcfId,
              name: "Mina_Secret.vcf.gz",
              location: secretPath,
              kind: "VCF",
              size_bytes: 190_000_000,
              status: "needs_fix",
              build: "GRCh38",
              readiness: { index: "missing" },
            },
          ],
        },
      ];
      const candidateJob = {
        id: "77777777-7777-4777-8777-777777777777",
        op: "qc/vcf",
        status: "succeeded",
        created: "2026-12-14T08:00:00Z",
        finished: "2026-12-14T08:01:00Z",
        inputs: { paths: [readySecretPath] },
      };
      const runningNonCardJob = {
        id: "88888888-8888-4888-8888-888888888888",
        op: "annotate/vep",
        status: "running",
        created: "2026-12-14T09:00:00Z",
        started: "2026-12-14T09:00:01Z",
        inputs: { paths: [readySecretPath] },
        progress: { stage: "annotating", fraction: 0.45, fraction_scope: "job" },
      };

      await withFileDetailApp(
        {
          remote: true,
          useNamesInLinks: false,
          people: pathBearingPeople,
          getJobs: () => [candidateJob, runningNonCardJob],
          getSaved: () => [{ source: readySecretPath, summary: candidateJob, result: { metrics: { records: 100 } } }],
          onSourceLookup: (src) => guardLookups.push(src),
          onStart: () => {
            throw new Error("Remote mode must never launch jobs");
          },
        },
        async (page, url) => {
          const jobsSettled = page.waitForResponse(
            (candidate) =>
              new URL(candidate.url()).pathname === "/api/next/jobs" && candidate.request().method() === "GET"
          );
          await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(readyVcfId)}`, {
            waitUntil: "domcontentloaded",
          });
          await jobsSettled;
          await page.getByRole("heading", { level: 1, name: "Ready_Secret.vcf.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture ready filename
          await page
            .locator("#file-vcf-qc")
            .getByText("VCF quality checks are only available on the computer hosting your library.")
            .waitFor();
          // Running non-card job renders JobProgress in #file-results-jobs.
          await page.locator("#file-results-jobs progress").waitFor();

          // Advance past the 250ms useSavedResults debounce window to prove zero source lookups fire.
          await page.waitForTimeout(350);
          assert.equal(
            guardLookups.length,
            0,
            "Remote guard must never issue /v1/jobs?source= even for a ready path-bearing candidate"
          );

          // Neither visible text NOR any [title] attribute (including JobProgress tooltips) may leak raw host paths!
          const domLeak = await page.evaluate(() => {
            const text = globalThis.document.body.textContent ?? "";
            const titles = Array.from(globalThis.document.querySelectorAll("[title]"))
              .map((el) => el.getAttribute("title") ?? "")
              .join("\n");
            return { text, titles };
          });
          assert.equal(
            domLeak.text.includes("/fixture/secret/host-only"),
            false,
            "Raw host path must not appear in DOM text"
          );
          assert.equal(
            domLeak.text.includes("host-only"),
            false,
            "Host folder name must not appear in remote DOM text"
          );
          assert.equal(
            domLeak.titles.includes("/fixture/secret/host-only"),
            false,
            "Raw host path must not appear in any title tooltip"
          );
          assert.equal(
            domLeak.titles.includes("host-only"),
            false,
            "Host folder name must not appear in any title tooltip"
          );

          // Open any overflow action menu if rendered and verify local reveal/delete/edit actions are absent.
          const actionMenu = page.getByLabel("Actions for Ready_Secret.vcf.gz", { exact: true }); // locator-guard: dynamic — fixture ready filename
          if ((await actionMenu.count()) > 0) {
            await actionMenu.click();
          }
          assert.equal(await page.getByRole("button", { name: "Show in folder" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: /^Remove .* from Genome/ }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Move to another person…" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Mark as generated" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Mark as lab original" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Inspect file" }).count(), 0);
          assert.equal(await page.getByRole("button", { name: "Check VCF stats" }).count(), 0);
          assert.equal(await page.getByRole("link", { name: "Options…" }).count(), 0);

          // Also verify needs_fix file hides Review fix in remote mode.
          await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(vcfId)}`, {
            waitUntil: "domcontentloaded",
          });
          await page.getByRole("heading", { level: 1, name: "Mina_Secret.vcf.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture needs_fix filename
          assert.equal(await page.getByRole("button", { name: "Review fix" }).count(), 0);
          assert.equal(guardLookups.length, 0);
        }
      );
    }
  );
  test("#2907 B5: generated-only filtering keeps one Add action and restores hidden files", async () => {
    const file = {
      id: cramId,
      name: "mina_30x.cram",
      location: cramPath,
      kind: "CRAM",
      size_bytes: 2e9,
      status: "ready",
      origin: "generated",
    };
    let files = [file];
    await withFileDetailApp({ people: () => [{ id: personId, name: "Mina Chen", files }] }, async (page, url) => {
      const personUrl = `${url}/next/people/${slugFor(personId)}`;
      await page.goto(personUrl);
      await page.getByRole("checkbox", { name: "Hide generated files (1)", exact: true }).check();
      // #2907 B5: a filter miss is not an empty person, and must not repeat Add files.
      await page.getByText("All listed files are hidden by the generated-files filter.", { exact: true }).waitFor();
      assert.equal(await page.getByText("No listed files for this person.", { exact: true }).count(), 0);
      assert.equal(await page.locator(`main a[href^="/next/add/"]`).count(), 1);
      const show = page.getByRole("button", { name: "Show generated files", exact: true });
      await show.focus();
      await page.keyboard.press("Enter");
      assert.equal(
        await page.getByRole("checkbox", { name: "Hide generated files (1)", exact: true }).isChecked(),
        false
      );
      assert.equal(
        await page
          .getByRole("checkbox", { name: "Hide generated files (1)", exact: true })
          .evaluate((input) => input === globalThis.document.activeElement),
        true
      );
      await page.getByRole("listitem").getByRole("link", { name: "mina_30x.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
      files = [];
      await page.reload();
      await page.getByText("No listed files for this person.", { exact: true }).waitFor();
      assert.equal(await page.getByRole("button", { name: "Show generated files", exact: true }).count(), 0);
      assert.equal(await page.locator("main").getByRole("link", { name: "Add files", exact: true }).count(), 1);
    });
  });

  test("#2907 B11: single and paired file repair stays in the primary action, not its overflow", async () => {
    const single = {
      id: cramId,
      name: "mina_30x.cram",
      location: cramPath,
      kind: "CRAM",
      size_bytes: 2e9,
      status: "needs_fix",
      issue: "Index is missing.",
    };
    const pair = [
      { ...single, id: fastqR1Id, name: "mina_R1.fastq.gz", location: fastqR1Path, kind: "FASTQ" },
      { ...single, id: fastqR2Id, name: "mina_R2.fastq.gz", location: fastqR2Path, kind: "FASTQ" },
    ];
    for (const files of [[single], pair]) {
      await withFileDetailApp({ people: () => [{ id: personId, name: "Mina Chen", files }] }, async (page, url) => {
        await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(files[0].id)}`);
        const header = page.locator(".file-header-actions");
        const primary = header.getByRole("button", { name: "Review fix", exact: true });
        await primary.waitFor();
        await header.locator("summary").click();
        // #2907 B11: opening overflow must not introduce a second repair action.
        assert.equal(await header.getByRole("button", { name: "Review fix", exact: true }).count(), 1);
        await page.keyboard.press("Escape");
        await primary.click();
        const dialog = page.getByRole("dialog", { name: "Review fix", exact: true });
        await dialog.waitFor();
        for (const file of files) {
          await dialog.getByText(file.name, { exact: true }).waitFor(); // locator-guard: dynamic — fixture repair filenames
        }
      });
    }
  });

  test("#2907 B15: launch failures keep one Options link in each calculation card", async () => {
    const cases = [
      ["CRAM", "mina_30x.cram", cramPath, "#person-coverage", "Calculate coverage"],
      ["CRAM", "mina_30x.cram", cramPath, "#person-file-origin", "Inspect file"],
      ["RAW", "mina_23andme_v5.zip", rawPath, "#person-microarray-stats", "Calculate microarray stats"],
      ["VCF", "mina.vcf.gz", vcfPath, "#file-vcf-qc", "Check VCF stats"],
    ];
    for (const [kind, name, location, section, action] of cases) {
      const file = { id: cramId, kind, name, location, size_bytes: 2e9, status: "ready" };
      await withFileDetailApp(
        {
          people: () => [{ id: personId, name: "Mina Chen", files: [file] }],
          onStart: () => ({
            status: 500,
            json: { error: { code: "internal", message: "Calculation could not start." } },
          }),
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(cramId)}`);
          const card = page.locator(section);
          const options = card.getByRole("link", { name: "Options…", exact: true });
          await options.waitFor();
          const href = await options.getAttribute("href");
          await card.getByRole("button", { name: action, exact: true }).click(); // locator-guard: dynamic — calculation action matrix
          await card.getByRole("alert").waitFor();
          await card.getByRole("link", { name: "Open Jobs", exact: true }).waitFor();
          // #2907 B15: retain the same destination once, outside the error's recovery actions.
          assert.equal(await options.count(), 1);
          assert.equal(await options.getAttribute("href"), href);
          assert.equal(await card.getByRole("alert").getByRole("link", { name: "Options…", exact: true }).count(), 0);
        }
      );
    }
  });
  test("#2907 B10: multiple FASTQ groups share one alignment instruction", async () => {
    const files = ["lane1.fastq.gz", "lane2.fastq.gz"].map((name, index) => ({
      id: String(index + 1).repeat(64),
      kind: "FASTQ",
      name,
      location: `/fixture/${name}`,
      size_bytes: 2e9,
      status: "ready",
    }));
    await withFileDetailApp({ people: () => [{ id: personId, name: "Mina Chen", files }] }, async (page, url) => {
      await page.goto(`${url}/next/people/${slugFor(personId)}`);
      await page.locator(".source-files .file-row").first().waitFor();
      assert.equal(
        await page
          .getByText("Most analyses need these reads aligned into a BAM or CRAM first.", { exact: true })
          .count(),
        1
      );
      assert.equal(await page.locator(".source-files .file-row").count(), 2);
      files.push({
        id: "9".repeat(64),
        kind: "CRAM",
        name: "alignment.cram",
        location: cramPath,
        size_bytes: 2e9,
        status: "ready",
      });
      await page.reload();
      await page
        .getByText("Analyses use alignment.cram; keep these reads if you may want to realign.", { exact: true })
        .waitFor();
      assert.equal(
        await page
          .getByText("Analyses use alignment.cram; keep these reads if you may want to realign.", { exact: true })
          .count(),
        1
      );
      assert.equal(
        await page
          .getByText("Most analyses need these reads aligned into a BAM or CRAM first.", { exact: true })
          .count(),
        0
      );
      files.splice(0, 2);
      await page.reload();
      await page.locator(".source-files .file-row").waitFor();
      assert.equal(await page.locator(".reads-note").count(), 0);
    });
  });

  test("#2907 B14: file detail omits only header-derived microarray fallback facts", async () => {
    const file = {
      id: rawId,
      kind: "RAW",
      name: "mina_23andme_v5.zip",
      location: rawPath,
      size_bytes: 2e9,
      status: "ready",
      build: "hg19",
      kit: "23andMe v5",
    };
    await withFileDetailApp(
      { people: () => [{ id: personId, name: "Mina Chen", files: [file] }] },
      async (page, url) => {
        await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(rawId)}`);
        const card = page.locator("#person-microarray-stats");
        await card.getByRole("button", { name: "Calculate microarray stats", exact: true }).waitFor();
        await card.getByText("Calculate microarray stats to see", { exact: false }).waitFor();
        assert.equal(await card.locator("dl").count(), 0);
        assert.match(await page.locator(".file-header-card").textContent(), /23andMe v5/);
      }
    );
  });

  for (const assumed of [false, true]) {
    test(`#2907 B14: measured microarray facts retain differing values and assumed build (${assumed})`, async () => {
      const file = {
        id: rawId,
        kind: "RAW",
        name: "mina_23andme_v5.zip",
        location: rawPath,
        size_bytes: 2e9,
        status: "ready",
        build: "hg19",
        kit: "23andMe v5",
      };
      await withFileDetailApp(
        {
          people: () => [{ id: personId, name: "Mina Chen", files: [file] }],
          getJobs: () => [
            { id: "measured-chip", op: "microarray/identify", status: "succeeded", inputs: { paths: [rawPath] } },
          ],
          getSaved: () => [
            {
              source: rawPath,
              summary: { id: "measured-chip", op: "microarray/identify", status: "succeeded", created: "2026-01-01" },
              result: {
                metrics: { probes: 700000, nocalls: 7000, build: "hg38" },
                details: { vendor_version: "Measured chip", ...(assumed ? { build_source: "assumed default" } : {}) },
              },
            },
          ],
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(rawId)}`);
          const card = page.locator("#person-microarray-stats");
          await card.getByText("Measured chip", { exact: true }).waitFor(); // locator-guard: dynamic — fixture measured chip differs from header
          assert.match(await card.locator("dl").textContent(), /700,000/);
          assert.match(await card.locator("dl").textContent(), /99%/);
          const build = card.locator("dl > div").filter({ has: page.getByText("Build", { exact: true }) });
          assert.match(await build.locator("dd").textContent(), /38/);
          assert.equal((await build.locator("dd").textContent()).includes("assumed"), assumed);
          assert.match(await page.locator(".file-header-card").textContent(), /23andMe v5/);
        }
      );
    });
  }

  for (const [kind, name, location, section, action] of [
    ["CRAM", "mina_30x.cram", cramPath, "#person-coverage", "Calculate coverage"],
    ["RAW", "mina_23andme_v5.zip", rawPath, "#person-microarray-stats", "Calculate microarray stats"],
    ["VCF", "mina.vcf.gz", vcfPath, "#file-vcf-qc", "Check VCF stats"],
  ]) {
    test(`#2907 B16: ${kind} keeps one live starting label and its disabled action`, async () => {
      let release;
      const pending = new Promise((resolve) => {
        release = resolve;
      });
      try {
        await withFileDetailApp(
          {
            people: () => [
              {
                id: personId,
                name: "Mina Chen",
                files: [{ id: cramId, kind, name, location, size_bytes: 2e9, status: "ready" }],
              },
            ],
            onStart: async () => {
              await pending;
              return { status: 500, json: { error: { code: "internal", message: "Could not start." } } };
            },
          },
          async (page, url) => {
            await page.goto(`${url}/next/people/${slugFor(personId)}/files/${slugFor(cramId)}`);
            const card = page.locator(section);
            await card.getByRole("button", { name: action, exact: true }).click(); // locator-guard: dynamic — calculation action matrix
            await card.getByRole("status").getByText("Starting…", { exact: true }).waitFor();
            assert.equal(await card.getByText("Starting…", { exact: true }).count(), 1);
            assert.equal(await card.getByRole("button", { name: action, exact: true }).isDisabled(), true); // locator-guard: dynamic — calculation action matrix
            release();
            await card.getByRole("alert").waitFor();
            // The button stays disabled until a jobs refresh shows the unconfirmed start made no job.
            await card.getByRole("button", { name: action, exact: true, disabled: false }).waitFor(); // locator-guard: dynamic — calculation action matrix
          }
        );
      } finally {
        release();
      }
    });
  }
});
