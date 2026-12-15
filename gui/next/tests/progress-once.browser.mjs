import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const gordonId = "a".repeat(32);
const adaId = "b".repeat(32);
const origFileId = "1".repeat(64);
const makingFileId = "2".repeat(64);
const adaFileId = "3".repeat(64);

async function visibleProgressBars(page) {
  return page.evaluate(() =>
    [...document.querySelectorAll("progress")]
      .filter((el) => {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && globalThis.getComputedStyle(el).visibility !== "hidden";
      })
      .map((el) => ({
        label: el.getAttribute("aria-label") ?? "",
        inSidebar: Boolean(el.closest(".sidebar")),
        inMain: Boolean(el.closest("main")),
      }))
  );
}

async function countVisibleText(page, pattern) {
  return page.evaluate((source) => {
    const regex = new RegExp(source, "g");
    const text = document.body.innerText ?? "";
    return (text.match(regex) ?? []).length;
  }, pattern.source);
}

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withProgressPage(browser, { jobsList, libraryPayload, realignJob }, fn) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  let page;
  let currentJobs = jobsList;
  let currentLibrary = libraryPayload;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  try {
    page = await context.newPage();
    page.setDefaultTimeout(15_000);
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(String(error)));

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/v1/library*", (route) => route.fulfill({ json: currentLibrary }));
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          workspace: "/fixture/workspace",
          bundleWorkspace: "/fixture/bundle",
          values: {},
          network: { consent: "granted", mode: "low" },
          setupLabels: {},
        },
      })
    );
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: currentJobs } }));
    await page.route("**/v1/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: currentJobs } }));
    await page.route("**/api/next/jobs/*/events", (route) =>
      route.fulfill({ contentType: "text/event-stream", body: "" })
    );
    await page.route("**/v1/jobs/*/events", (route) => route.fulfill({ contentType: "text/event-stream", body: "" }));
    await page.route("**/api/next/jobs/*/log*", (route) => route.fulfill({ contentType: "text/plain", body: "" }));
    await page.route("**/v1/jobs/*/log*", (route) => route.fulfill({ contentType: "text/plain", body: "" }));
    await page.route("**/api/next/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route("**/api/next/jobs/job-gordon-realign*", (route) => {
      if (route.request().url().includes("/events") || route.request().url().includes("/log")) return route.fallback();
      return route.fulfill({ json: realignJob });
    });
    await page.route("**/api/next/references", (route) =>
      route.fulfill({
        json: {
          downloadsAvailable: true,
          status: {
            referenceLibrary: { path: "/fixtures/ref", exists: true },
            referenceGenomeLibrary: { path: "/fixtures/ref/genomes", available: true },
            genomes: [],
          },
          listing: {
            genomes: [
              {
                code: "hs38",
                name: "GRCh38 (hs38)",
                file: "hs38.fa.gz",
                build: "GRCh38",
                size_bytes: 1_000_000_000,
                description: "Standard GRCh38 reference",
              },
            ],
          },
          folders: { state: "ready", missing: [], canCreate: false },
        },
      })
    );

    const nav = page.getByRole("navigation", { name: "WGS Extract" });
    await fn(page, nav, (nextJobs, nextLibrary) => {
      currentJobs = nextJobs;
      if (nextLibrary !== undefined) currentLibrary = nextLibrary;
    });
    assert.deepEqual(pageErrors, [], "No Svelte or runtime errors should occur");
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
      throw new globalThis.AggregateError([primaryError, ...teardownErrors], "Progress page failed during teardown");
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) throw new globalThis.AggregateError(teardownErrors, "Progress page teardown failed");
}

test(
  "#2286: every screen shows at most one progress view per running job across Library, Person, Jobs and References",
  { timeout: 90_000 },
  async (t) => {
    const [url, browser] = await runConcurrent([startPreview(t), launchBrowser(t)]);

    const realignJob = {
      id: "job-gordon-realign",
      op: "reads/realign",
      status: "running",
      created: "2026-12-06T09:00:00Z",
      started: "2026-12-06T09:01:00Z",
      inputs: { paths: ["/fixture/gordon_grch37.bam"] },
      progress: { stage: "align", fraction: 0.64, fraction_scope: "job", eta_s: 900 },
    };
    const refJob = {
      id: "job-ref-hs38",
      op: "ref/library",
      status: "running",
      lane: "download",
      created: "2026-12-06T09:02:00Z",
      started: "2026-12-06T09:02:30Z",
      reference_download: { code: "hs38", library: "/fixtures/ref" },
      progress: {
        stage: "download",
        message: "hs38",
        fraction: 0.45,
        fraction_scope: "job",
        bytes_done: 450_000_000,
        bytes_total: 1_000_000_000,
        eta_s: 120,
      },
    };
    const sharedRelateJob = {
      id: "job-relate-pair",
      op: "ancestry/relate",
      status: "running",
      created: "2026-12-06T09:03:00Z",
      started: "2026-12-06T09:03:10Z",
      inputs: { paths: ["/fixture/gordon_grch37.bam", "/fixture/ada_wgs.cram"] },
      progress: { stage: "relate", fraction: 0.35, fraction_scope: "job", eta_s: 300 },
    };
    const bgzfJob = {
      id: "job-ada-bgzf",
      op: "vcf/compress",
      status: "running",
      created: "2026-12-06T09:04:00Z",
      started: "2026-12-06T09:04:10Z",
      inputs: { paths: ["/fixture/ada.vcf"] },
      progress: { stage: "compress", fraction: 0.52, fraction_scope: "job", eta_s: 180 },
    };
    const gordonBgzfJob = {
      id: "job-gordon-bgzf",
      op: "vcf/compress",
      status: "running",
      created: "2026-12-06T09:05:00Z",
      started: "2026-12-06T09:05:10Z",
      inputs: { paths: ["/fixture/gordon.vcf"] },
      progress: { stage: "compress", fraction: 0.4, fraction_scope: "job", eta_s: 120 },
    };

    const baseLibraryPayload = {
      version: "v1",
      people: [
        {
          id: gordonId,
          name: "Gordon McDonald",
          files: [
            {
              id: origFileId,
              name: "gordon_grch37.bam",
              location: "/fixture/gordon_grch37.bam",
              kind: "BAM",
              build: "GRCh37",
              size_bytes: 28_000_000_000,
              status: "ready",
              active_job: realignJob.id,
              coverage: { scope: "whole_file", sampled: true, mean_depth: 29.4, mapped_pct: 99.1, chromosomes: [] },
            },
            {
              id: makingFileId,
              name: "gordon_grch38.cram",
              location: "/fixture/gordon_grch38.cram",
              kind: "CRAM",
              build: "GRCh38",
              size_bytes: 12_000_000_000,
              status: "being_made",
              job: realignJob.id,
              source_ids: [origFileId],
              sources_complete: true,
            },
          ],
        },
        {
          id: adaId,
          name: "Ada Lovelace",
          files: [
            {
              id: adaFileId,
              name: "ada_wgs.cram",
              location: "/fixture/ada_wgs.cram",
              kind: "CRAM",
              build: "GRCh38",
              size_bytes: 18_500_000_000,
              status: "ready",
              coverage: { scope: "whole_file", sampled: true, mean_depth: 34.2, mapped_pct: 99.4, chromosomes: [] },
            },
          ],
        },
      ],
      unassigned: [],
      unlisted: [],
    };

    const sharedRelateLibraryPayload = {
      ...baseLibraryPayload,
      people: [
        {
          ...baseLibraryPayload.people[0],
          files: [{ ...baseLibraryPayload.people[0].files[0], active_job: undefined }],
        },
        baseLibraryPayload.people[1],
      ],
    };

    const adaBgzfLibraryPayload = {
      ...sharedRelateLibraryPayload,
      people: [
        sharedRelateLibraryPayload.people[0],
        {
          ...sharedRelateLibraryPayload.people[1],
          files: [
            adaFileId && sharedRelateLibraryPayload.people[1].files[0],
            {
              id: "4".repeat(64),
              name: "ada.vcf.gz",
              location: "/fixture/ada.vcf.gz",
              kind: "VCF",
              size_bytes: 50_000_000,
              status: "being_made",
              job: bgzfJob.id,
            },
          ],
        },
      ],
    };

    const pendingGordonLibraryPayload = {
      ...adaBgzfLibraryPayload,
      people: [
        {
          ...adaBgzfLibraryPayload.people[0],
          files: [
            { ...adaBgzfLibraryPayload.people[0].files[0], active_job: realignJob.id },
            {
              id: "5".repeat(64),
              name: "gordon.vcf.gz",
              location: "/fixture/gordon.vcf.gz",
              kind: "VCF",
              size_bytes: 40_000_000,
              status: "being_made",
              job: gordonBgzfJob.id,
            },
          ],
        },
        adaBgzfLibraryPayload.people[1],
      ],
    };

    await runConcurrent([
      // 1–6. Single realign job across Library, Person, Jobs, and Job result.
      withProgressPage(
        browser,
        { jobsList: [realignJob], libraryPayload: baseLibraryPayload, realignJob },
        async (page, nav) => {
          // 1. Library (People view): single progress bar in main table, none in sidebar.
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 15 min left/), 1);
          assert.equal(await countVisibleText(page, /\b64%/), 1);

          // 1b. Searching for Ada hides Gordon's row, so Gordon's sidebar card appears; clearing search restores the table bar.
          const librarySearch = page.getByRole("searchbox", { name: "Filter people or files", exact: true });
          await librarySearch.fill("Ada");
          await nav.getByRole("link", { name: /Realign Gordon McDonald/ }).waitFor();
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
          ]);
          await librarySearch.fill("");
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor({ state: "hidden" });
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);

          // 2. Library (All files view): single progress bar in Gordon's header, none in sidebar or gordon_grch38.cram row.
          await page.getByText("All files", { exact: true }).click();
          await page.getByText("gordon_grch38.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          await page.getByText("Being made", { exact: true }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 15 min left/), 1);
          assert.equal(await countVisibleText(page, /\b64%/), 1);

          // 3. Gordon's Person page: single progress bar in the realign banner, none in sidebar or file row.
          await nav.locator("a.person-nav").filter({ hasText: "Gordon McDonald" }).click();
          await page.getByRole("heading", { name: "Gordon McDonald", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
          await page.getByText("A new alignment is being made").waitFor();
          await page.getByText("gordon_grch38.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
          await page.getByText("Being made", { exact: true }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 15 min left/), 1);
          assert.equal(await countVisibleText(page, /\b64%/), 1);

          // 4. Ada's Person page: Gordon's job isn't shown on Ada's page, so the sidebar is the single progress view.
          await nav.locator("a.person-nav").filter({ hasText: "Ada Lovelace" }).click();
          await page.getByRole("heading", { name: "Ada Lovelace", exact: true }).waitFor(); // locator-guard: dynamic — fixture person name
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
          ]);

          // 5. Jobs page: JobCard shows the running job, sidebar hides it.
          await nav.getByRole("link", { name: /^Jobs/ }).click();
          await page.getByRole("heading", { name: "Jobs", exact: true }).waitFor();
          await page.locator("article.job-card progress").waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Progress for Realign Gordon McDonald", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 15 min left/), 1);

          // 6. Job result page (running job): JobResult has no bar, so sidebar keeps the one progress view.
          await page.getByRole("link", { name: "View job", exact: true }).click();
          await page.getByText("Results appear here when the job finishes.").waitFor();
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
          ]);
        }
      ),

      // 7 & 9. Two distinct jobs (realign + reference download), then non-realign being_made file on Person page.
      withProgressPage(
        browser,
        { jobsList: [realignJob, refJob], libraryPayload: baseLibraryPayload, realignJob },
        async (page, nav, setFixture) => {
          await page.goto(`${url}/next/references/genomes`, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { name: "Reference genomes", exact: true }).waitFor();
          await page.getByRole("progressbar", { name: "Progress for hs38" }).waitFor();
          await nav.getByRole("link", { name: /Realign Gordon McDonald/ }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
            { label: "Progress for hs38", inSidebar: false, inMain: true },
          ]);
          assert.equal(await nav.getByRole("link", { name: /hs38/ }).count(), 0);

          // On Library with both jobs running, Gordon's row shows realign and sidebar falls back to hs38 download.
          await nav.getByRole("link", { name: "Library", exact: true }).click();
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          await nav.getByRole("link", { name: /Download reference hs38/ }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await nav.getByRole("link", { name: /Realign Gordon McDonald/ }).count(), 0);

          // On Jobs with both running, main shows both JobCards and sidebar shows neither.
          await nav.getByRole("link", { name: /^Jobs/ }).click();
          await page.getByRole("progressbar", { name: "Progress for Realign Gordon McDonald" }).waitFor();
          await page.getByRole("progressbar", { name: "Progress for Download reference hs38" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Progress for Realign Gordon McDonald", inSidebar: false, inMain: true },
            { label: "Progress for Download reference hs38", inSidebar: false, inMain: true },
          ]);

          // 9. Non-realign being_made file on Person page: FileRow shows the bar and sidebar hides that job.
          setFixture([bgzfJob], adaBgzfLibraryPayload);
          await page.goto(`${url}/next/people/${slugFor(adaId)}`, { waitUntil: "domcontentloaded" });
          await page.getByRole("progressbar", { name: "Progress for ada.vcf.gz" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Progress for ada.vcf.gz", inSidebar: false, inMain: true },
          ]);
        }
      ),

      // 8 & 10. Multi-person shared job, then pending file job absent from the People summary.
      withProgressPage(
        browser,
        { jobsList: [sharedRelateJob], libraryPayload: sharedRelateLibraryPayload, realignJob },
        async (page, nav, setFixture) => {
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 5 min left/), 1);
          await page.getByText("All files", { exact: true }).click();
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          assert.equal(await countVisibleText(page, /About 5 min left/), 1);

          // 10. Pending file job absent from the People summary still shows in the sidebar until All files renders its row.
          setFixture([realignJob, gordonBgzfJob], pendingGordonLibraryPayload);
          await page.goto(`${url}/next/`, { waitUntil: "domcontentloaded" });
          await page.getByRole("table", { name: "Library", exact: true }).getByRole("progressbar").waitFor();
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor();
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: true, inMain: false },
            { label: "Job progress", inSidebar: false, inMain: true },
          ]);
          await page.getByText("All files", { exact: true }).click();
          await page.getByRole("progressbar", { name: "Progress for gordon.vcf.gz" }).waitFor();
          await nav.getByRole("progressbar", { name: "Job progress" }).waitFor({ state: "hidden" });
          assert.deepEqual(await visibleProgressBars(page), [
            { label: "Job progress", inSidebar: false, inMain: true },
            { label: "Progress for gordon.vcf.gz", inSidebar: false, inMain: true },
          ]);
        }
      ),
    ]);
  }
);
