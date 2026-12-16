import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "a".repeat(32);
const bamId = "b".repeat(64);
const fastqId = "c".repeat(64);
const vcfId = "d".repeat(64);
const onlineId = "e".repeat(64);

const bamPath = "/fixture/ada/ada.cram";
const fastqPath = "/fixture/ada/Nebula_ada_R1.fastq.gz";
const vcfPath = "/fixture/ada/Sequencing_com_ada.vcf.gz";
const onlinePath = "/fixture/ada/cloud_only.cram";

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

async function withOriginPersonPage({ remote = false, people, getJobs, getSaved, onStart }, fn) {
  const context = await sharedBrowser.newContext({ viewport: { width: 1440, height: 900 } });
  let page;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    page = await context.newPage();
    page.setDefaultTimeout(15_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-file-origin";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote,
          network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
          values: { keep_awake: false },
        },
      })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "v1", people: people(), unassigned: [], unlisted: [] } })
    );
    await page.route("**/api/next/library", (route) =>
      route.fulfill({ json: { version: "v1", people: people(), unassigned: [], unlisted: [] } })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/jobs?detail=1*", (route) =>
      route.fulfill({ json: { jobs: getJobs(), complete: true } })
    );
    await page.route("**/api/next/jobs/events*", (route) =>
      route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
    );
    await page.route("**/v1/jobs?source=*", (route) => {
      const source = new URL(route.request().url()).searchParams.get("source");
      const matches = getSaved().filter((item) => item.source === source);
      return route.fulfill({ json: { jobs: matches.map(({ summary }) => summary) } });
    });
    await page.route(/\/v1\/jobs\/[^/?]+$/, (route) => {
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
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "File origin page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "File origin page teardown failed");
  }
  return result;
}

describe("person-file-origin", { concurrency: 2 }, () => {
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
        throw errors.length === 1 ? errors[0] : new globalThis.AggregateError(errors, "File origin suite setup failed");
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
    if (errors.length > 1) throw new globalThis.AggregateError(errors, "File origin suite teardown failed");
  });

  test(
    "#2740: File details & origin card renders saved BAM origin, inspects FASTQ and VCF inline, and respects online_only",
    { timeout: 60_000 },
    async () => {
      const bamInfoJobId = "11111111-1111-4111-8111-111111111111";
      let jobs = [
        {
          id: bamInfoJobId,
          op: "info",
          status: "succeeded",
          created: "2026-12-13T09:00:00Z",
          finished: "2026-12-13T09:00:01Z",
          inputs: { paths: [bamPath] },
        },
      ];
      let saved = [
        {
          source: bamPath,
          summary: {
            id: bamInfoJobId,
            op: "info",
            status: "succeeded",
            finished: "2026-12-13T09:00:01Z",
          },
          result: {
            details: {
              file_origin: {
                lab: "BGI",
                lab_source: "header",
                machine: "MGI DNB T7 v2x",
                machine_source: "read_name",
                platform: "DNBSEQ",
                aligner: "bwa-mem2 2.2.1",
                flowcell: "E200012345L1",
                run_date: "2025-01-10",
                sample_id: "ADA01",
                reference: "hs38DH",
                read_length: 149,
                paired: true,
                insert_size: 311,
              },
            },
          },
        },
      ];
      const started = [];

      const people = () => [
        {
          id: personId,
          name: "Ada Origin",
          files: [
            {
              id: bamId,
              name: "ada.cram",
              location: bamPath,
              kind: "CRAM",
              size_bytes: 12_000_000_000,
              status: "ready",
              build: "GRCh38",
              ref: "hs38DH",
            },
            {
              id: fastqId,
              name: "Nebula_ada_R1.fastq.gz",
              location: fastqPath,
              kind: "FASTQ",
              size_bytes: 6_000_000_000,
              status: "ready",
            },
            {
              id: vcfId,
              name: "Sequencing_com_ada.vcf.gz",
              location: vcfPath,
              kind: "VCF",
              size_bytes: 180_000_000,
              status: "ready",
              build: "GRCh38",
            },
            {
              id: onlineId,
              name: "cloud_only.cram",
              location: onlinePath,
              kind: "CRAM",
              size_bytes: 11_000_000_000,
              status: "online_only",
            },
          ],
        },
      ];

      await withOriginPersonPage(
        {
          people,
          getJobs: () => jobs,
          getSaved: () => saved,
          onStart: (op, body, request) => {
            const id = request.headers()["x-wgse-job-id"] || `job-${started.length + 1}`;
            started.push({ op, body, id });
            if (op === "fastq/info") {
              const finished = "2026-12-13T09:05:00Z";
              jobs = [
                ...jobs,
                { id, op, status: "succeeded", created: finished, finished, inputs: { paths: [fastqPath] } },
              ];
              saved = [
                ...saved,
                {
                  source: fastqPath,
                  summary: { id, op, status: "succeeded", finished },
                  result: {
                    details: {
                      file_origin: {
                        lab: "Nebula Genomics",
                        lab_source: "filename",
                        machine: "MGI DNB T7 v2x",
                        platform: "DNBSEQ",
                        read_length: 150,
                        paired: true,
                      },
                    },
                  },
                },
              ];
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            if (op === "vcf/info") {
              const finished = "2026-12-13T09:06:00Z";
              jobs = [
                ...jobs,
                { id, op, status: "succeeded", created: finished, finished, inputs: { paths: [vcfPath] } },
              ];
              saved = [
                ...saved,
                {
                  source: vcfPath,
                  summary: { id, op, status: "succeeded", finished },
                  result: {
                    details: {
                      file_origin: {
                        lab: "Sequencing.com",
                        lab_source: "filename",
                        caller: "DRAGEN 4.2.4",
                        reference: "GRCh38",
                        sample_count: 1,
                        sample_id: "ADA01",
                      },
                    },
                  },
                },
              ];
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            return { status: 202, json: { id, op, status: "succeeded" } };
          },
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(personId)}`, { waitUntil: "domcontentloaded" });
          const section = page.locator("#person-file-origin");
          await section.getByRole("heading", { name: "File details & origin" }).waitFor();

          // 1. Saved BAM inspection renders immediately without launching a job.
          await section.getByText("BGI (from header)").waitFor();
          assert.equal(await section.getByText("MGI DNB T7 v2x").isVisible(), true); // locator-guard: dynamic — fixture sequencer
          assert.equal(await section.getByText("DNBSEQ").isVisible(), true);
          assert.equal(await section.getByText("bwa-mem2 2.2.1").isVisible(), true); // locator-guard: dynamic — fixture aligner
          assert.equal(await section.getByText("149 bp · Paired-end (311 bp insert)").isVisible(), true);
          assert.equal(await section.getByText("E200012345L1").isVisible(), true); // locator-guard: dynamic — fixture flowcell
          assert.equal(await section.getByText("2025-01-10").isVisible(), true); // locator-guard: dynamic — fixture run date
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).isVisible(), true);
          assert.equal(await section.getByRole("link", { name: "View report" }).isVisible(), true);
          assert.equal(started.length, 0);

          // 2. Switch to FASTQ and launch one-click fastq/info.
          await section.getByLabel("File").selectOption(fastqId);
          await section.getByRole("button", { name: "Inspect file" }).waitFor();
          await waitForPostResponse(page, url, "/v1/ops/fastq/info", () =>
            section.getByRole("button", { name: "Inspect file" }).click()
          );
          await section.getByText("Nebula Genomics (from filename)").waitFor();
          assert.equal(await section.getByText("150 bp · Paired-end").isVisible(), true);
          assert.equal(started[0].op, "fastq/info");
          assert.deepEqual(started[0].body, { input: fastqPath });

          // 3. Switch to VCF and launch one-click vcf/info.
          await section.getByLabel("File").selectOption(vcfId);
          await section.getByRole("button", { name: "Inspect file" }).waitFor();
          await waitForPostResponse(page, url, "/v1/ops/vcf/info", () =>
            section.getByRole("button", { name: "Inspect file" }).click()
          );
          await section.getByText("DRAGEN 4.2.4").waitFor(); // locator-guard: dynamic — fixture caller
          assert.equal(await section.getByText("Sequencing.com (from filename)").isVisible(), true);
          assert.equal(started[1].op, "vcf/info");
          assert.deepEqual(started[1].body, { vcf_input: vcfPath });

          // 4. Switch to online_only file: no launch button, safe status message.
          await section.getByLabel("File").selectOption(onlineId);
          await section.getByText("Stored online only").waitFor();
          assert.equal(await section.getByRole("button", { name: "Inspect file" }).count(), 0);
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).count(), 0);

          await assertMainFits(page);
        }
      );
    }
  );

  test("#2740: File details & origin card is strictly read-only in remote sessions", { timeout: 60_000 }, async () => {
    const bamInfoJobId = "22222222-2222-4222-8222-222222222222";
    const jobs = [
      {
        id: bamInfoJobId,
        op: "info",
        status: "succeeded",
        created: "2026-12-13T09:00:00Z",
        finished: "2026-12-13T09:00:01Z",
        inputs: { paths: [bamPath] },
      },
    ];
    const saved = [
      {
        source: bamPath,
        summary: { id: bamInfoJobId, op: "info", status: "succeeded", finished: "2026-12-13T09:00:01Z" },
        result: {
          details: {
            file_origin: {
              lab: "Dante Labs",
              lab_source: "header",
              machine: "Illumina Novaseq 6000",
            },
          },
        },
      },
    ];
    const people = () => [
      {
        id: personId,
        name: "Ada Remote",
        files: [
          {
            id: bamId,
            name: "ada.cram",
            location: bamPath,
            kind: "CRAM",
            size_bytes: 12_000_000_000,
            status: "ready",
          },
        ],
      },
    ];

    await withOriginPersonPage(
      {
        remote: true,
        people,
        getJobs: () => jobs,
        getSaved: () => saved,
        onStart: () => {
          throw new Error("Remote session must never launch inspection jobs");
        },
      },
      async (page, url) => {
        await page.goto(`${url}/next/people/${slugFor(personId)}`, { waitUntil: "domcontentloaded" });
        const section = page.locator("#person-file-origin");
        await section.getByRole("heading", { name: "File details & origin" }).waitFor();
        await section.getByText("Dante Labs (from header)").waitFor();
        assert.equal(await section.getByText("Illumina Novaseq 6000").isVisible(), true); // locator-guard: dynamic — fixture sequencer
        assert.equal(await section.getByRole("button", { name: "Inspect file" }).count(), 0);
        assert.equal(await section.getByRole("button", { name: "Re-inspect" }).count(), 0);
        assert.equal(await section.getByRole("link", { name: "Options…" }).count(), 0);
        assert.equal(await section.getByRole("link", { name: "View report" }).isVisible(), true);
      }
    );
  });
});
