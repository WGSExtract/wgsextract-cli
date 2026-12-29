import assert from "node:assert/strict";
import test, { after, before, describe } from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const personId = "a".repeat(32);
const bamId = "b".repeat(64);
const fastqR1Id = "c".repeat(64);
const fastqR2Id = "f".repeat(64);
const standaloneR2Id = "0".repeat(64);
const vcfId = "d".repeat(64);
const onlineId = "e".repeat(64);

const bamPath = "/fixture/ada/ada.cram";
const fastqR1Path = "/fixture/ada/Nebula_ada_R1.fastq.gz";
const fastqR2Path = "/fixture/ada/Nebula_ada_R2.fastq.gz";
const standaloneR2Path = "/fixture/ada/lane2/Nebula_lane2_R2.fastq.gz";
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

async function withOriginPersonPage(
  { remote = false, people, getJobs, getSaved, onStart, onSourceLookup, getGlobalSseBody },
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
      route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: getGlobalSseBody ? getGlobalSseBody() : "",
      })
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
    "#2740: File details & origin renders saved BAM/R2 FASTQ origin, launches read-only info/fastq/vcf, and avoids blink during unrelated job progress",
    { timeout: 60_000 },
    async () => {
      const bamInfoJobId = "11111111-1111-4111-8111-111111111111";
      const runningJobId = "99999999-9999-4999-8999-999999999999";
      const sourceLookups = [];
      let jobs = [
        {
          id: bamInfoJobId,
          op: "inspect",
          status: "succeeded",
          created: "2026-12-13T09:00:00Z",
          finished: "2026-12-13T09:00:01Z",
          inputs: { paths: [bamPath] },
        },
        {
          id: runningJobId,
          op: "call/small",
          status: "running",
          created: "2026-12-13T09:02:00Z",
          started: "2026-12-13T09:02:01Z",
          progress: { stage: "calling", fraction: 0.25, fraction_scope: "job" },
        },
      ];
      let saved = [
        {
          source: bamPath,
          summary: {
            id: bamInfoJobId,
            op: "inspect",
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
      let sseStep = 0;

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
              id: fastqR1Id,
              name: "Nebula_ada_R1.fastq.gz",
              location: fastqR1Path,
              kind: "FASTQ",
              size_bytes: 6_000_000_000,
              status: "ready",
            },
            {
              id: fastqR2Id,
              name: "Nebula_ada_R2.fastq.gz",
              location: fastqR2Path,
              kind: "FASTQ",
              size_bytes: 6_000_000_000,
              status: "ready",
            },
            {
              id: standaloneR2Id,
              name: "Nebula_lane2_R2.fastq.gz",
              location: standaloneR2Path,
              kind: "FASTQ",
              size_bytes: 5_000_000_000,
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
          onSourceLookup: (src) => sourceLookups.push(src),
          getGlobalSseBody: () => {
            sseStep += 1;
            const payload = JSON.stringify({
              job_id: runningJobId,
              progress: { stage: "calling", fraction: Math.min(0.95, 0.25 + sseStep * 0.1), fraction_scope: "job" },
            });
            return `event: progress\ndata: ${payload}\n\n`;
          },
          onStart: (op, body, request) => {
            const id = request.headers()["x-wgse-job-id"] || `job-${started.length + 1}`;
            started.push({ op, body, id });
            if (op === "inspect" && body.input === bamPath) {
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            if (op === "inspect" && body.input === fastqR1Path) {
              const finished = "2026-12-13T09:05:00Z";
              // Job list only records R1 in inputs.paths; daemon resolves sibling R2 too!
              jobs = [
                ...jobs,
                { id, op, status: "succeeded", created: finished, finished, inputs: { paths: [fastqR1Path] } },
              ];
              const fqResult = {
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
              };
              saved = [
                ...saved,
                { source: fastqR1Path, summary: { id, op, status: "succeeded", finished }, result: fqResult },
                { source: fastqR2Path, summary: { id, op, status: "succeeded", finished }, result: fqResult },
                { source: standaloneR2Path, summary: { id, op, status: "succeeded", finished }, result: fqResult },
              ];
              return { status: 202, json: { id, op, status: "succeeded" } };
            }
            if (op === "inspect" && body.input === vcfPath) {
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
          await page.getByRole("heading", { level: 1, name: "Ada Origin" }).waitFor(); // locator-guard: dynamic — fixture person name
          assert.equal(await page.locator("#person-file-origin").count(), 0);

          // Open ada.cram File Detail page by clicking its filename in the file list.
          await page.locator("a.file-title-link", { hasText: "ada.cram" }).click();
          await page.getByRole("heading", { level: 1, name: "ada.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          const section = page.locator("#person-file-origin");
          await section.getByRole("heading", { name: "File details & origin" }).waitFor();

          // 1. Saved BAM inspection renders immediately without launching a job.
          await section.getByText("BGI (from header)").waitFor();
          const sequencing = page.getByRole("region", { name: "Sequencing details", exact: true });
          assert.equal(await sequencing.getByText("MGI DNB T7 v2x", { exact: true }).isVisible(), true); // locator-guard: dynamic — fixture sequencer
          assert.equal(await sequencing.getByText("DNBSEQ", { exact: true }).isVisible(), true);
          assert.equal(await section.getByText("bwa-mem2 2.2.1").isVisible(), true); // locator-guard: dynamic — fixture aligner
          for (const value of ["149 bp", "Paired-end", "311 bp"]) {
            assert.equal(await sequencing.getByText(value, { exact: true }).isVisible(), true);
          }
          assert.equal(await section.getByText("MGI DNB T7 v2x", { exact: true }).count(), 0); // locator-guard: dynamic — fixture sequencer belongs only in Coverage
          assert.equal(await section.getByText("E200012345L1").isVisible(), true); // locator-guard: dynamic — fixture flowcell
          assert.equal(await section.getByText("2025-01-10").isVisible(), true); // locator-guard: dynamic — fixture run date
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).isVisible(), true);
          assert.equal(await section.getByRole("link", { name: "View report" }).isVisible(), true);
          assert.equal(started.length, 0);

          // 2. Unrelated running job progress update causes ZERO extra /v1/jobs?source= requests and ZERO card blink
          //    even well past the 250ms saved-results debounce window, checking live element visibility on every step.
          await page.clock.install();
          await page.evaluate(() => {
            const isFactVisible = () => {
              const sec = globalThis.document.querySelector("#person-file-origin");
              if (!sec || !sec.isConnected) return false;
              const secStyle = globalThis.getComputedStyle(sec);
              if (secStyle.display === "none" || secStyle.visibility === "hidden") return false;
              const rect = sec.getBoundingClientRect();
              if (rect.width <= 0 || rect.height <= 0) return false;
              const dds = Array.from(sec.querySelectorAll("dd"));
              return dds.some((dd) => {
                if (!dd.isConnected || !dd.textContent?.includes("BGI (from header)")) return false;
                const st = globalThis.getComputedStyle(dd);
                const r = dd.getBoundingClientRect();
                return st.display !== "none" && st.visibility !== "hidden" && r.width > 0 && r.height > 0;
              });
            };
            globalThis.__originIsFactVisible = isFactVisible;
            globalThis.__originBlinked = !isFactVisible();
            const observer = new globalThis.MutationObserver(() => {
              if (!isFactVisible()) globalThis.__originBlinked = true;
            });
            observer.observe(globalThis.document.body, {
              childList: true,
              subtree: true,
              characterData: true,
              attributes: true,
              attributeFilter: ["hidden", "style", "class"],
            });
            globalThis.__originObserver = observer;
          });
          const lookupsBeforeProgress = sourceLookups.length;
          jobs = jobs.map((job) =>
            job.id === runningJobId
              ? { ...job, progress: { stage: "calling", fraction: 0.72, fraction_scope: "job" } }
              : job
          );
          const jobsRefresh = page.waitForResponse(
            (candidate) =>
              new URL(candidate.url()).pathname === "/api/next/jobs" && candidate.request().method() === "GET"
          );
          await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
          const refreshed = await jobsRefresh;
          await refreshed.finished();
          // Step past the 250ms debounce timer in saved-results.svelte.ts, checking live visibility on every step.
          for (let step = 0; step < 8; step += 1) {
            await page.clock.fastForward(50);
            const stillVisible = await page.evaluate(() => Boolean(globalThis.__originIsFactVisible?.()));
            assert.equal(stillVisible, true, `File origin fact became invisible at step ${step}`);
          }
          const blinked = await page.evaluate(() => {
            globalThis.__originObserver?.disconnect();
            return Boolean(globalThis.__originBlinked);
          });
          assert.equal(sourceLookups.length, lookupsBeforeProgress, "Unrelated job progress must not re-fetch source");
          assert.equal(blinked, false, "File details & origin card must never blink during unrelated job progress");
          assert.equal(await section.getByText("BGI (from header)").isVisible(), true);

          // 3. Re-inspect on BAM sends cache: false (zero NAS writes).
          await waitForPostResponse(page, url, "/v1/ops/inspect", () =>
            section.getByRole("button", { name: "Re-inspect" }).click()
          );
          assert.deepEqual(started[0].body, { input: bamPath, detailed: false, cache: false });

          // 4. Navigate back to Person page; paired R1/R2 FASTQ mates collapse into one row ("Nebula_ada_R1/R2.fastq.gz");
          //    click it to open File Detail page showing both mates and launch one-click inspect,
          //    then open standalone R2 (absent from inputs.paths) and verify R2 resolves saved origin from daemon!
          await page.locator("a.top-back").click();
          await page.getByRole("heading", { level: 1, name: "Ada Origin" }).waitFor(); // locator-guard: dynamic — fixture person name
          assert.equal(await page.locator("a.file-title-link", { hasText: "Nebula_ada_R1/R2.fastq.gz" }).count(), 1);
          assert.equal(await page.locator("a.file-title-link", { hasText: "Nebula_ada_R2.fastq.gz" }).count(), 0);
          await page.locator("a.file-title-link", { hasText: "Nebula_ada_R1/R2.fastq.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "Nebula_ada_R1/R2.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture paired filename
          await page.getByText("Nebula_ada_R1.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture R1 mate
          await page.getByText("Nebula_ada_R2.fastq.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture R2 mate
          await section.getByRole("button", { name: "Inspect file" }).waitFor();
          await waitForPostResponse(page, url, "/v1/ops/inspect", () =>
            section.getByRole("button", { name: "Inspect file" }).click()
          );
          await section.getByText("Nebula Genomics (from filename)").waitFor();
          assert.equal(await section.getByText("150 bp · Paired-end").isVisible(), true);
          assert.equal(started[1].op, "inspect");
          assert.deepEqual(started[1].body, { input: fastqR1Path });

          await page.locator("a.top-back").click();
          await page.getByRole("heading", { level: 1, name: "Ada Origin" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.locator("a.file-title-link", { hasText: "Nebula_lane2_R2.fastq.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "Nebula_lane2_R2.fastq.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture standalone R2
          await section.getByText("Nebula Genomics (from filename)").waitFor();
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).isVisible(), true);

          // 5. Open VCF File Detail page and launch one-click inspect.
          await page.locator("a.top-back").click();
          await page.getByRole("heading", { level: 1, name: "Ada Origin" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.locator("a.file-title-link", { hasText: "Sequencing_com_ada.vcf.gz" }).click();
          await page.getByRole("heading", { level: 1, name: "Sequencing_com_ada.vcf.gz", exact: true }).waitFor(); // locator-guard: dynamic — fixture VCF filename
          await section.getByRole("button", { name: "Inspect file" }).waitFor();
          await waitForPostResponse(page, url, "/v1/ops/inspect", () =>
            section.getByRole("button", { name: "Inspect file" }).click()
          );
          await section.getByText("DRAGEN 4.2.4").waitFor(); // locator-guard: dynamic — fixture caller
          assert.equal(await section.getByText("Sequencing.com (from filename)").isVisible(), true);
          assert.equal(started[2].op, "inspect");
          assert.deepEqual(started[2].body, { input: vcfPath });

          // 6. Open online_only file: no launch button, safe status message.
          await page.locator("a.top-back").click();
          await page.getByRole("heading", { level: 1, name: "Ada Origin" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.locator("a.file-title-link", { hasText: "cloud_only.cram" }).click();
          await page.getByRole("heading", { level: 1, name: "cloud_only.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture online-only filename
          await section.getByText("Stored online only").waitFor();
          assert.equal(await section.getByRole("button", { name: "Inspect file" }).count(), 0);
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).count(), 0);

          await assertMainFits(page);
        }
      );
    }
  );

  test(
    "#2740: Real remote session (no local file path) makes zero /v1/jobs?source= requests and renders read-only host notice",
    { timeout: 60_000 },
    async () => {
      const sourceLookups = [];
      // Real /api/next/library responses strip `location` / `path` in remote mode.
      const people = () => [
        {
          id: personId,
          name: "Ada Remote",
          files: [
            {
              id: bamId,
              name: "ada.cram",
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
          getJobs: () => [],
          getSaved: () => [],
          onSourceLookup: (src) => sourceLookups.push(src),
          onStart: () => {
            throw new Error("Remote session must never launch inspection jobs");
          },
        },
        async (page, url) => {
          await page.goto(`${url}/next/people/${slugFor(personId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { level: 1, name: "Ada Remote" }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.locator("a.file-title-link", { hasText: "ada.cram" }).click();
          await page.getByRole("heading", { level: 1, name: "ada.cram", exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          const section = page.locator("#person-file-origin");
          await section.getByRole("heading", { name: "File details & origin" }).waitFor();
          await section.getByText("Available on host device").waitFor();
          await section
            .getByText("File header inspection is only available on the computer hosting your library.")
            .waitFor();
          assert.equal(sourceLookups.length, 0, "Remote session must never issue path-based /v1/jobs?source= requests");
          assert.equal(await section.getByRole("button", { name: "Inspect file" }).count(), 0);
          assert.equal(await section.getByRole("button", { name: "Re-inspect" }).count(), 0);
          assert.equal(await section.getByRole("link", { name: "Options…" }).count(), 0);
        }
      );
    }
  );
});
