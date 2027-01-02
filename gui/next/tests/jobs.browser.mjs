import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { assertMainFits, launchBrowser, pressTab, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";
import { advancePoll, withPausedPollClock } from "./poll-clock.mjs";

const output = fileURLToPath(new URL("../../../out/w2b/", import.meta.url));

async function openBrowser(t, { installClock = false } = {}) {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light", locale: "en-US" });
  if (installClock) await page.clock.install();
  return { page, url };
}

async function advanceAbortedPoll(page, getCount, matchRequest, expectedIntervalMs) {
  const before = getCount();
  const maxBudgetMs = expectedIntervalMs + Math.min(1_000, expectedIntervalMs);
  const tickMs = Math.min(500, Math.max(100, Math.floor(expectedIntervalMs / 2)));
  const failed = page.waitForEvent("requestfailed", { predicate: matchRequest, timeout: 5_000 });
  void failed.catch(() => undefined);
  await withPausedPollClock(page, maxBudgetMs, async (advanced) => {
    while (getCount() === before && advanced < maxBudgetMs) {
      await page.evaluate(() => new Promise((resolve) => globalThis.queueMicrotask(resolve)));
      if (getCount() > before) break;
      const step = Math.min(tickMs, maxBudgetMs - advanced);
      await page.clock.fastForward(step);
      advanced += step;
    }
    // Aborted requests also finish asynchronously outside the fake clock.
    await failed;
    assert.ok(getCount() > before, `Expected aborted poll within ${maxBudgetMs}ms of fake time`);
  });
}

test(
  "#2009: remote files open in the browser or download while local folder actions remain",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const context = page.context();
    let remote = true;
    const report = "qc-report.html";
    const archive = "qc-bundle.zip";
    const reportId = "a".repeat(43);
    const archiveId = "b".repeat(43);
    const job = {
      id: "saved-qc",
      op: "fastq/fastqc",
      status: "succeeded",
      created: "2026-12-04",
      result: { outputs: [{ path: `/allowed/${report}` }, { path: `/allowed/${archive}` }] },
    };
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote, network: { consent: "deferred" } } })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people: [], unassigned: [] } })
    );
    await page.route("**/api/next/library", (route) =>
      route.fulfill({
        json: {
          people: [],
          unassigned: [{ id: "c".repeat(64), name: "example.vcf.gz", kind: "VCF", size_bytes: 100, status: "ready" }],
        },
      })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
    await page.route("**/api/next/jobs/saved-qc?connect=1", (route) => route.fulfill({ json: job }));
    await page.route("**/api/next/jobs/saved-qc/outputs", (route) =>
      route.fulfill({
        json: {
          folderReceipt: reportId,
          files: [
            { name: report, receipt: reportId, state: "available", viewable: true, size_bytes: 110 },
            { name: archive, receipt: archiveId, state: "available", viewable: false, size_bytes: 420 },
          ],
        },
      })
    );
    await context.route("**/api/next/files/jobs/saved-qc/**", (route) => {
      if (route.request().method() === "POST") {
        assert.equal(route.request().headers()["x-gfc-token"], "fixture-shell");
        return route.fulfill({ json: { ok: true } });
      }
      if (route.request().url().endsWith("/view")) {
        return route.fulfill({
          contentType: "text/html",
          headers: { "content-security-policy": "sandbox; default-src 'none'" },
          body: '<h1>QC report contents</h1><script>document.body.dataset.reportScript = "ran"</script>',
        });
      }
      return route.fulfill({
        contentType: "application/octet-stream",
        headers: { "content-disposition": `attachment; filename="${archive}"` },
        body: "archive fixture",
      });
    });
    const region = page.getByRole("region", { name: "Files made" });
    const nativeFolder = region.getByRole("button", { name: "Open output folder", exact: true });
    const shots = fileURLToPath(new URL("../../../out/remote-artifacts/", import.meta.url));
    await mkdir(shots, { recursive: true });
    await page.goto(`${url}/next/jobs/saved-qc`);
    const view = region.getByRole("button", { name: `View: ${report}` });
    await view.waitFor();
    assert.equal(await nativeFolder.count(), 0);
    assert.equal(await region.getByRole("button", { name: /^Open:/ }).count(), 0);
    await page.getByText("Connected to the app", { exact: true }).waitFor();
    await page.getByText("Log", { exact: true }).click();
    await page.getByText(/Job logs can contain private paths/).waitFor();
    assert.equal(await page.getByRole("link", { name: "Download full log" }).count(), 0);
    await page.screenshot({ path: `${shots}remote-job-result.png`, fullPage: true });
    const popup = page.waitForEvent("popup");
    await view.click();
    const tab = await popup;
    await tab.getByRole("heading", { name: "QC report contents" }).waitFor(); // locator-guard: dynamic — fixture page or action label
    assert.equal(await tab.locator("body").getAttribute("data-report-script"), null);
    await tab.close();
    const download = page.waitForEvent("download");
    await region.getByRole("button", { name: `Download: ${archive}` }).click();
    assert.equal((await download).suggestedFilename(), archive);
    await page.goto(`${url}/next/`);
    await page.getByRole("button", { name: "Download: example.vcf.gz" }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
    assert.equal(await page.getByRole("button", { name: /^Open:/ }).count(), 0);
    remote = false;
    await page.goto(`${url}/next/jobs/saved-qc`);
    await page.reload();
    await nativeFolder.waitFor();
    await region.getByText("/allowed/qc-report.html", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
    assert.equal(await page.getByRole("banner").locator(".computer-status:not(.visually-hidden)").count(), 0);
    assert.equal(await page.getByRole("banner").getByText("Connected to the app", { exact: true }).count(), 0);
    assert.equal(await page.getByRole("banner").getByText("This computer", { exact: true }).count(), 0);
    await assertMainFits(page);
    await page.screenshot({ path: `${shots}local-job-result.png`, fullPage: true });

    await page.addInitScript(() => {
      globalThis.__WGSEXTRACT_GUI_TAURI__ = true;
      globalThis.window.open = () => {
        throw new Error("The webview does not support browser tabs");
      };
    });
    await page.reload();
    const row = region.getByRole("listitem").filter({ hasText: report });
    await row.getByRole("button", { name: `Open: ${report}` }).waitFor();
    await row.getByLabel(`Actions for ${report}`).click();
    assert.equal(await row.getByRole("button", { name: "View", exact: true }).count(), 0);
    const save = page.waitForRequest((request) => request.url().endsWith(`/${reportId}/save`));
    await row.getByRole("button", { name: "Download", exact: true }).click();
    assert.equal((await save).method(), "POST");
    // #2009 review: only a folder or link at the chosen path gets that message.
    for (const [code, shown] of [
      ["source_changed", "Couldn't open or download this file."],
      ["save_destination_not_file", "Choose a file name: that path is a folder or link."],
    ]) {
      await page.route(`**/${reportId}/save`, (route) =>
        route.fulfill({ status: 409, json: { error: "Conflict", code } })
      );
      await row.getByLabel(`Actions for ${report}`).click();
      await row.getByRole("button", { name: "Download", exact: true }).click();
      await row.getByRole("alert").getByText(shown, { exact: false }).waitFor();
      await page.unroute(`**/${reportId}/save`);
    }
    await page.route("**/api/next/jobs/saved-qc/log", (route) =>
      route.fulfill({ body: "Local log\n", headers: { "x-wgse-full-log": `/next-job-log/saved-qc/${reportId}` } })
    );
    await page.route("**/api/next/files/logs/saved-qc/save", (route) => route.fulfill({ json: { ok: true } }));
    await page.getByText("Log", { exact: true }).click();
    const saveLog = page.waitForRequest((request) => request.url().endsWith("/logs/saved-qc/save"));
    await page.getByRole("button", { name: "Download full log" }).click();
    assert.equal((await saveLog).method(), "POST");
  }
);

test("#2009: a reference-blocked job links to recovery without claiming a result", { timeout: 45_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  page.setDefaultTimeout(10_000);
  page.setDefaultTimeout(15_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const job = {
    id: "reference-needed",
    op: "reads/realign",
    status: "failed",
    kind: "job",
    created: "2026-12-04",
    output_count: 0,
    error: { code: "reference_missing", message: "The matching reference is not installed." },
  };
  await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs: [job] } }));
  await page.route("**/api/next/jobs/reference-needed?connect=1", (route) => route.fulfill({ json: job }));
  await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
  const work = page.getByRole("region", { name: "Needs you" }).getByRole("article", { name: "Realign genome" });
  await work.getByRole("link", { name: "Review reference data" }).waitFor();
  assert.equal(await work.getByRole("link", { name: "View result" }).count(), 0);
  await work.getByRole("link", { name: "View job", exact: true }).press("Enter");
  await page.getByText("No result details were recorded for this job.").waitFor();
  assert.equal(await page.getByRole("button", { name: "Show in folder" }).count(), 0);
  await page.getByRole("main").getByRole("link", { name: "Review reference data" }).press("Enter");
  await page.waitForURL(/\/next\/references\/genomes$/);
});

test(
  "#2180: public-data fallback routes non-genome jobs to Reference data and ref/get to Reference genomes",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    page.setDefaultTimeout(15_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const microarrayJob = {
      id: "microarray-batch-cancelled",
      op: "microarray/make",
      status: "cancelled",
      kind: "job",
      created: "2026-12-06",
      output_count: 0,
      error: { code: "public_data_missing", message: "Cancelled because this batch needs Microarray targets." },
    };
    const genomeJob = {
      id: "genome-download-cancelled",
      op: "ref/get",
      status: "cancelled",
      kind: "job",
      created: "2026-12-06",
      output_count: 0,
      error: { code: "public_data_missing", message: "Reference genome download requires consent." },
    };
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) =>
      route.fulfill({ json: { jobs: [microarrayJob, genomeJob] } })
    );
    await page.route("**/api/next/jobs/microarray-batch-cancelled?connect=1", (route) =>
      route.fulfill({ json: microarrayJob })
    );
    await page.route("**/api/next/jobs/genome-download-cancelled?connect=1", (route) =>
      route.fulfill({ json: genomeJob })
    );

    await page.goto(`${url}/next/jobs/microarray-batch-cancelled`, { waitUntil: "domcontentloaded" });
    const microarrayLink = page.getByRole("main").getByRole("link", { name: "Review reference data" });
    await microarrayLink.waitFor();
    assert.equal(await microarrayLink.getAttribute("href"), "/next/references/data");

    await page.goto(`${url}/next/jobs/genome-download-cancelled`, { waitUntil: "domcontentloaded" });
    const genomeLink = page.getByRole("main").getByRole("link", { name: "Review reference data" });
    await genomeLink.waitFor();
    assert.equal(await genomeLink.getAttribute("href"), "/next/references/genomes");
  }
);

test(
  "#2009: live job output pauses scrollback and exposes a bounded copy and full log",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t, { installClock: true });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
      Object.defineProperty(globalThis.navigator, "clipboard", {
        value: {
          async writeText(value) {
            globalThis.sessionStorage.setItem("clipboard", value);
          },
        },
      });
    });
    const command = "wgsextract reads sort --input '/allowed/resolved with spaces.bam' --network off";
    const job = {
      id: "live-output",
      op: "reads/sort",
      status: "running",
      created: "2026-12-04T00:00:00Z",
      invocation: { shell: "posix", command },
    };
    await page.route("**/api/next/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [job] } }));
    await page.route("**/api/next/jobs/live-output?connect=1", (route) => route.fulfill({ json: job }));
    await page.route("**/api/next/jobs/live-output/events", (route) => route.fulfill({ status: 503 }));
    const lines = Array.from({ length: 60 }, (_, n) => `First pass ${n}\n`).join("");
    const full = `/next-job-log/${job.id}/${"A".repeat(43)}`;
    let body = lines;
    let logReads = 0;
    await page.route("**/api/next/jobs/live-output/log", (route) => {
      logReads += 1;
      return route.fulfill({ body, headers: { "x-wgse-full-log": full } });
    });
    await page.goto(`${url}/next/jobs/${job.id}`);
    assert.equal(await page.getByLabel("Recorded command").textContent(), command);
    await page.getByRole("button", { name: "Copy command" }).click();
    await page.getByText("Command copied.").waitFor();
    assert.equal(await page.evaluate(() => globalThis.sessionStorage.getItem("clipboard")), command);
    await page.getByText("Log", { exact: true }).click();
    const output = page.getByRole("region", { name: "Job output" });
    await output.getByText(/First pass 59/).waitFor();
    await page.waitForFunction(() => document.querySelector("pre[aria-label='Job output']").scrollTop > 0);
    await output.evaluate((node) => {
      node.scrollTop = 0;
    });
    const follow = page.getByRole("button", { name: "Jump to latest output" });
    await follow.waitFor();
    body = "Older text".repeat(35_000) + "\nA new line from stderr\n";
    await advancePoll(
      page,
      () => logReads,
      (request) => new URL(request.url()).pathname === "/api/next/jobs/live-output/log" && request.method() === "GET",
      1_200
    );
    assert.match(await output.textContent(), /First pass 0/);
    await follow.click();
    await output.getByText(/A new line from stderr/).waitFor();
    await assertMainFits(page);
    await page.getByText(/Earlier output isn’t shown/).waitFor();
    await page.getByRole("button", { name: "Download full log" }).waitFor();
    await page.getByRole("button", { name: "Copy visible log" }).click();
    await page.getByText("Log copied.").waitFor();
    const copied = await page.evaluate(() => globalThis.sessionStorage.getItem("clipboard"));
    assert.ok(copied.length <= 256 * 1024);
    assert.match(copied, /A new line from stderr\n$/);
  }
);

test(
  "#2117: the Y job result reports recorded support and keeps QC in the marker disclosure",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const currentMetrics = {
      haplogroup: "BT*",
      path_derived_markers: 12,
      path_ancestral_markers: 3,
      terminal_derived_markers: 2,
      terminal_ancestral_markers: 0,
      qc1_score: 1,
      qc2_score: 1,
      qc3_score: 0.5,
    };
    await page.route(/\/api\/next\/jobs\/(?:recorded|legacy)-y\?connect=1$/, (route) => {
      const legacy = route.request().url().includes("/legacy-y");
      return route.fulfill({
        json: {
          id: legacy ? "legacy-y" : "recorded-y",
          op: "lineage/y",
          status: "succeeded",
          result: { metrics: legacy ? { haplogroup: "R-M269", qc_score: 1 } : currentMetrics },
        },
      });
    });
    await page.goto(`${url}/next/jobs/recorded-y`);
    const result = page.getByRole("region", { name: "Saved Y haplogroup" });
    await result
      .getByText("Supported by 12 derived markers along the path (3 ancestral); 2 on the final branch.") // locator-guard: dynamic — composed fixture marker counts
      .waitFor();
    await result.getByText("Low confidence: basal call").waitFor();
    await result.getByText("Few supporting markers").waitFor();
    await result.getByText("Conflicting markers along the path").waitFor();
    const qc = result.getByText(/QC1 \(1\): Agreement/);
    await qc.waitFor({ state: "hidden" });
    await result.getByText("Marker evidence", { exact: true }).click();
    await qc.waitFor();
    await result.getByText(/QC2 \(1\): Share of derived markers on the final branch/).waitFor();
    await result.getByText(/QC3 \(0.5\): Share of informative ancestor branches/).waitFor();
    await result.getByText("On the final branch: 0 ancestral.").waitFor();
    await result.getByText(/QC scores are not confidence estimates/).waitFor();

    await page.goto(`${url}/next/jobs/legacy-y`);
    await result.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture result value
    assert.doesNotMatch(
      await result.innerText(),
      /Marker evidence|Supported by|Few supporting markers|Conflicting markers|QC/
    );
  }
);

test(
  "#2083: Jobs shows working-copy progress and the saved path-free size after reload",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t, { installClock: true });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          network: { mode: "off", consent: "deferred" },
          workingCopyLabels: {
            copying: "Preparing a working copy on SSD…",
            jobUsage: "Working copy on SSD: %{size}, removed after %{hours} h idle.",
          },
        },
      })
    );
    let phase = "first";
    let jobPolls = 0;
    const firstCopy = { bytes: 2e9, idle_hours: 6 };
    const copying = { stage: "working_copy", message: "/private/tmp/cache/sensitive.cram" };
    const phases = {
      first: { status: "running", progress: copying },
      ready: {
        status: "running",
        progress: { stage: "working_copy", working_copy: firstCopy },
        working_copy: firstCopy,
      },
      second: { status: "running", progress: copying, working_copy: firstCopy },
      finished: { status: "succeeded", progress: { stage: "finish" }, working_copy: { bytes: 3e9, idle_hours: 6 } },
    };
    await page.route("**/api/next/jobs/cache-job?connect=1", (route) => {
      jobPolls += 1;
      return route.fulfill({
        json: {
          id: "cache-job",
          op: "call/small",
          created: "2026-01-01",
          ...phases[phase],
        },
      });
    });
    const isCacheJobRequest = (request) =>
      new URL(request.url()).pathname === "/api/next/jobs/cache-job" && request.method() === "GET";
    await page.goto(`${url}/next/jobs/cache-job`);
    const details = page.getByRole("region", { name: "Details" });
    const preparing = details.getByText("Preparing a working copy on SSD…");
    const firstSummary = details.getByText("Working copy on SSD: 2 GB, removed after 6 h idle.");
    const finalSummary = details.getByText("Working copy on SSD: 3 GB, removed after 6 h idle.");
    await preparing.waitFor();
    phase = "ready";
    await advancePoll(page, () => jobPolls, isCacheJobRequest, 3_000);
    await firstSummary.waitFor();
    await preparing.waitFor({ state: "hidden" });
    phase = "second";
    await advancePoll(page, () => jobPolls, isCacheJobRequest, 3_000);
    await preparing.waitFor();
    await firstSummary.waitFor();
    phase = "finished";
    await advancePoll(page, () => jobPolls, isCacheJobRequest, 3_000);
    await finalSummary.waitFor();
    await page.reload();
    await finalSummary.waitFor();
    assert.doesNotMatch(await details.innerText(), /\/private\//);
  }
);

test(
  "#2009: the installed Library starts the CLI before the first passive Jobs snapshot",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    let listening = false;
    const library = `${url}/v1/library`;
    await page.route(`${library}?include_unlisted=1`, async (route) => {
      const response = await route.fetch({ url: library });
      listening = true;
      await route.fulfill({ response });
    });
    await page.route(`${url}/api/next/jobs?detail=1`, (route) =>
      listening ? route.fulfill({ json: { jobs: [] } }) : route.fulfill({ status: 503 })
    );
    const snapshot = page.waitForResponse(`${url}/api/next/jobs?detail=1`);
    await page.goto(`${url}/next/`);
    assert.equal((await snapshot).status(), 200);
  }
);

test("Jobs renders live mock progress, confirmation, reconnect and saved results", { timeout: 55_000 }, async (t) => {
  const { page, url } = await openBrowser(t, { installClock: true });
  const mutations = [];
  page.on("request", (request) => {
    if (request.method() !== "GET") mutations.push(request.url());
  });

  // Keep the empty-state screenshot and route swap from consuming idle polls.
  await withPausedPollClock(page, 6_000, async () => {
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.goto(`${url}/next/jobs`);
    await page.getByRole("heading", { name: "No jobs yet" }).waitFor();
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: `${output}/jobs-empty-light.png`, animations: "disabled" });
    await page.unroute("**/v1/jobs?detail=1");

    let jobsPolls = 0;
    await page.route("**/v1/jobs?detail=1", async (route) => {
      jobsPolls += 1;
      const response = await route.fetch();
      const { jobs } = await response.json();
      await route.fulfill({
        response,
        json: {
          jobs: [
            ...jobs,
            {
              id: "fixture-download",
              op: "ref/get",
              lane: "download",
              kind: "job",
              status: "running",
              created: "2099-01-01",
              progress: {
                stage: "download",
                step: "download:reference.fa.gz",
                fraction: 0.5,
                fraction_scope: "step",
                bytes_done: 512,
                bytes_total: 1024,
                eta_s: 30,
              },
            },
          ],
        },
      });
    });
    const response = page.waitForResponse(
      (reply) => new URL(reply.url()).pathname === "/v1/jobs" && reply.request().method() === "GET",
      { timeout: 5_000 }
    );
    void response.catch(() => undefined);
    await page.clock.fastForward(5_000);
    await (await response).finished();
    await page
      .getByRole("region", { name: "Downloads", exact: true })
      .getByText("512 bytes of 1 kB transferred", { exact: false })
      .waitFor();
    assert.equal(jobsPolls, 1);
  });
  await verifyJobsWorkflow(page, url, mutations);
});

test("#2009: missing PGS data on a person offers download review", { timeout: 60_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const originalID = "aecc8e89-0591-4de8-b19e-c36eb4f2c5d5";
  const jobs = [
    {
      id: originalID,
      op: "health/pgs",
      status: "interrupted",
      created: "2026-01-01T04:20:00Z",
      review_download: true,
    },
    {
      id: "pgs-needs-catalog",
      op: "health/pgs",
      status: "failed",
      created: "2026-01-01T04:21:00Z",
      rerun_of: originalID,
      review_download: true,
      error: {
        code: "public_data_missing",
        message:
          "Missing public reference data: PGS Catalog metadata for PGS000297. Rerun 'wgsextract health pgs --download'.",
      },
      inputs: { paths: ["/fixtures/nucleus_dna_download.vcf.gz"], sample_selected: false },
      origin: { surface: "person", people: ["ada"] },
    },
    {
      id: "index-first",
      op: "reads/index",
      status: "failed",
      created: "2026-01-01T04:22:00Z",
      analysis_key: "index-input",
    },
    {
      id: "index-second",
      op: "reads/index",
      status: "succeeded",
      created: "2026-01-01T04:24:00Z",
      analysis_key: "index-input",
    },
    { id: "sort-dismiss", op: "reads/sort", status: "failed", created: "2026-01-01T04:25:00Z" },
  ].map((job) => ({ kind: "job", output_count: 0, ...job }));
  const dismissedJobIDs = [];
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  await page.route(/\/v1\/library(?:\?|$)/, (route) =>
    route.fulfill({
      json: {
        people: [
          {
            id: "ada",
            name: "Ada",
            files: [
              {
                id: "variants",
                name: "nucleus_dna_download.vcf.gz",
                kind: "VCF",
                status: "ready",
                size_bytes: 120_000_000,
                location: "/fixtures/nucleus_dna_download.vcf.gz",
              },
            ],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
  await page.route("**/api/next/jobs/pgs-needs-catalog?connect=1", (route) =>
    route.fulfill({ json: jobs.find(({ id }) => id === "pgs-needs-catalog") })
  );
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: { dismissedJobIDs, network: { mode: "full", consent: "accepted" } },
    })
  );
  await page.route("**/api/state/save", (route) => {
    const id = route.request().postDataJSON().state.dismissJobID;
    if (id !== "sort-dismiss") return route.fulfill({ status: 400, json: {} });
    dismissedJobIDs.push(id);
    return route.fulfill({ json: { dismissedJobIDs } });
  });
  await page.route("**/v1/jobs/pgs-needs-catalog/rerun", (route) => {
    const { approval, resume, review } = route.request().postDataJSON();
    if (!review || resume) return route.fulfill({ status: 400, json: {} });
    if (approval === "fresh-review") {
      jobs.push({
        id: "approved-pgs",
        op: "health/pgs",
        status: "succeeded",
        created: "2026-01-01T04:26:00Z",
        rerun_of: "pgs-needs-catalog",
        kind: "job",
        output_count: 1,
      });
      return route.fulfill({ status: 202, json: { id: "approved-pgs" } });
    }
    return route.fulfill({
      status: 409,
      json: {
        error: { code: "job_network_consent_required" },
        consent: {
          mode: "full",
          approval: "fresh-review",
          origins: ["https://www.pgscatalog.org"],
          files: ["PGS000297.json"],
          folders: ["/fixtures/catalog"],
        },
      },
    });
  });
  await page.goto(`${url}/next/people/${slugFor("ada")}`, { waitUntil: "domcontentloaded" });
  const banner = page.getByRole("complementary", { name: "Job needs attention" });
  await banner.getByText("Required public data is missing", { exact: true }).waitFor();
  assert.equal(await banner.getByText(/wgsextract health pgs --download/).isVisible(), false);
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}person-job-recovery-${page.context().browser().browserType().name()}.png` });
  await banner.getByRole("button", { name: "Review download and run again" }).click();
  const personConsent = page.getByRole("dialog");
  await personConsent.getByText("https://www.pgscatalog.org").waitFor(); // locator-guard: dynamic — runtime URL
  await personConsent.getByRole("button", { name: "Cancel", exact: true }).click();
  assert.equal(
    jobs.some(({ id }) => id === "approved-pgs"),
    false
  );
  await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
  const attention = page.getByRole("region", { name: "Needs you" });
  const history = page.getByRole("region", { name: "History" });
  const pgs = attention.getByRole("article", { name: "Polygenic scores" });
  const reviewRow = pgs.getByRole("button", { name: "Review download and run again" });
  await reviewRow.waitFor();
  assert.equal(await reviewRow.getAttribute("data-kind"), null, "Jobs rows use secondary recovery buttons");
  const previous = pgs.getByRole("link", { name: /Run again of the .+ run/ });
  assert.equal(await previous.getAttribute("href"), `/next/jobs/${originalID.slice(0, 8)}`);
  assert.equal(await pgs.getByText(originalID, { exact: false }).count(), 0);
  assert.equal(await pgs.getByRole("button", { name: "Run again", exact: true }).count(), 0);
  await history.getByText("Failed · Resolved").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
  await pgs.getByRole("link", { name: "View job" }).click();
  await page.getByRole("heading", { name: /Polygenic scores/ }).waitFor();
  // #2907 D3: only the descriptive origin links to the previous attempt.
  const previousAttempt = page.locator(`main a[href="/next/jobs/${originalID.slice(0, 8)}"]`);
  assert.equal(await previousAttempt.count(), 1);
  assert.match(await previousAttempt.innerText(), /^Run again of the .+ run$/);
  assert.equal(await page.getByRole("link", { name: "View previous attempt", exact: true }).count(), 0); // locator-guard: dynamic — #2907 D3 removed duplicate link regression
  await page.getByRole("button", { name: "Review download and run again" }).click();
  const resultConsent = page.getByRole("dialog");
  await resultConsent.getByText("https://www.pgscatalog.org").waitFor(); // locator-guard: dynamic — runtime URL
  await resultConsent.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
  await reviewRow.click();
  const consent = page.getByRole("dialog");
  await consent.getByRole("heading", { name: "Review download and run again" }).waitFor();
  await consent.getByText("https://www.pgscatalog.org").waitFor(); // locator-guard: dynamic — runtime URL
  await consent.getByRole("button", { name: "Allow download and run again" }).click();
  await pgs.waitFor({ state: "hidden" });
  await attention
    .getByRole("article", { name: "Sort alignment" })
    .getByRole("button", { name: "Dismiss from Needs you" })
    .click();
  await history.getByText("Failed · Dismissed").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
  await page.reload({ waitUntil: "domcontentloaded" });
  await history.getByText("Failed · Dismissed").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
  assert.equal(await attention.getByRole("article").count(), 0);
});

test(
  "Jobs names known people and never infers queue position, timing or unreported steps",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const created = "2026-01-01";
    await page.route("**/v1/library", (route) =>
      route.fulfill({
        json: {
          people: [
            { id: "ada", name: "Ada", files: [{ id: "input", name: "example.bam", status: "ready" }] },
            {
              id: "other",
              name: "Output folder",
              files: [
                {
                  id: "output",
                  name: "aligned.bam",
                  status: "ready",
                  job: "running",
                  source_ids: ["input"],
                  person_sources_complete: true,
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/v1/jobs?detail=1", (route) =>
      route.fulfill({
        json: {
          jobs: [
            { id: "running", op: "reads/realign", status: "running", created },
            { id: "background", op: "tools/list", status: "running", created },
            { id: "queued", op: "reads/sort", status: "queued", created },
            {
              id: "transfer",
              op: "ref/get",
              lane: "download",
              status: "queued",
              created,
              queue: { position: 2, eta_s: 30, reason: "download_slot" },
            },
            {
              id: "failed-sort",
              op: "reads/sort",
              status: "failed",
              created,
              error: { message: "Output disk is full." },
            },
            {
              id: "failed-index",
              op: "reads/index",
              status: "failed",
              created,
              error: { message: "Index couldn’t be written." },
            },
            ...Array.from({ length: 8 }, (_, i) => ({
              id: `saved-${i}`,
              op: "reads/index",
              status: "succeeded",
              created,
            })),
            { id: "inventory", op: "ref/list", status: "succeeded", created },
          ],
        },
      })
    );
    await page.route("**/v1/jobs/running/events", (route) =>
      route.fulfill({
        contentType: "text/event-stream",
        body: [
          { step: "Extract reads", step_status: "succeeded" },
          { step: "Align reads", step_status: "running", fraction: 0.4, fraction_scope: "step" },
        ]
          .map((data, i) => `id: ${i + 1}\nevent: progress\ndata: ${JSON.stringify(data)}\n\n`)
          .join(""),
      })
    );
    await page.goto(`${url}/next/jobs`);
    const running = page.getByRole("article", { name: "Realign Ada" });
    const timeline = running.getByRole("list", { name: "Reported steps for Realign Ada" });
    await timeline.getByText("Extract reads").waitFor();
    await timeline.getByText("Align reads").waitFor();
    assert.equal(await timeline.getByRole("listitem").count(), 2);
    assert.equal(await page.getByRole("article", { name: /List installed programs|deps\/list/ }).count(), 0);
    const attention = page.getByRole("region", { name: "Needs you" });
    await attention.getByText("Output disk is full.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    await attention.getByText("Index couldn’t be written.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await page.getByRole("alert").count(), 0);
    const queued = page.getByRole("region", { name: "Queued", exact: true });
    await queued.getByText("Waiting to start", { exact: true }).waitFor();
    assert.doesNotMatch(await queued.innerText(), /Queue position|Starts in/);
    const downloads = page.getByRole("region", { name: "Downloads", exact: true });
    await downloads.getByText("Waiting for a download slot · Queue position 2 · Starts in about 30 sec").waitFor(); // locator-guard: dynamic — composed fixture queue position and estimate
    await downloads.getByRole("button", { name: "Remove" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Keep job" }).click();
    const history = page.getByRole("region", { name: "History" });
    const more = history.getByRole("button", { name: "Show 3 older jobs" }); // locator-guard: dynamic — fixture-derived count
    await more.waitFor();
    assert.equal(await history.getByRole("listitem").count(), 5);
    await more.click();
    assert.equal(await history.getByRole("listitem").count(), 8);
    await history.getByRole("button", { name: "Show fewer jobs" }).click();
    assert.equal(await history.getByRole("listitem").count(), 5);
  }
);

test("#2009: jobs with the same operation are distinguishable by person and input", { timeout: 60_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const first = "/genomes/ada.cram";
  const second = "/genomes/grace.cram";
  const third = "/incoming/grace.cram";
  const coverage = (id, status, path, extra = {}) => ({
    id,
    status,
    op: "qc/coverage",
    recipe_selector: "quick",
    created: "2026-12-04",
    inputs: { paths: [path] },
    ...extra,
  });
  const saved = coverage("saved", "succeeded", second);
  await page.route("**/v1/library", (route) =>
    route.fulfill({
      json: {
        people: [
          { id: "ada", name: "Ada Lovelace", files: [{ id: "a", name: "ada.cram", path: first, status: "ready" }] },
          {
            id: "grace",
            name: "Grace Hopper",
            files: [{ id: "g", name: "grace.cram", path: second, status: "ready" }],
          },
        ],
        unassigned: [],
      },
    })
  );
  await page.route("**/v1/jobs?detail=1", (route) =>
    route.fulfill({
      json: {
        jobs: [
          coverage("running", "running", first, {
            origin: { surface: "person", people: ["Ada Lovelace"] },
            progress: { stage: "tool", step: "tool:samtools" },
          }),
          coverage("first", "queued", second, {
            queue: { position: 1, reason: "analysis_slot", blocking_job: "running" },
          }),
          coverage("second", "queued", third, {
            queue: { position: 2, reason: "analysis_slot", blocking_job: "running" },
          }),
          coverage("failed", "failed", first, {
            failure: { reason: "missing_tool", tools: ["samtools"] },
            error: { message: "Missing required optional tool(s): samtools. Run: /fixture/pixi install" },
          }),
          saved,
          {
            id: "pair",
            op: "ancestry/relate",
            status: "succeeded",
            created: saved.created,
            inputs: { paths: [first, second] },
            batch_member: true,
          },
        ],
      },
    })
  );
  await page.route("**/v1/jobs/running/events", (route) => route.fulfill({ status: 503 }));
  await page.route("**/v1/jobs/saved", (route) => route.fulfill({ json: saved }));
  await page.goto(`${url}/next/jobs`);
  const running = page
    .getByRole("region", { name: "Running", exact: true })
    .getByRole("article", { name: /Quick coverage estimate for Ada Lovelace · ada\.cram/i });
  await running.getByText("Running samtools", { exact: true }).waitFor();
  await running.getByText(/From Ada Lovelace’s page/).waitFor();
  assert.doesNotMatch(await running.innerText(), /tool:/);
  assert.equal(await running.getByText("ada.cram", { exact: true }).getAttribute("title"), first); // locator-guard: dynamic — fixture filename

  const rail = page.getByRole("navigation").getByRole("link", { name: /Quick coverage estimate for Ada Lovelace/i });
  assert.equal(await rail.count(), 0);
  const queued = page.getByRole("region", { name: "Queued", exact: true });
  const grace = queued.getByRole("article", { name: /Grace Hopper · genomes\/grace\.cram/ });
  await grace
    .getByText(/Waiting for Quick coverage estimate for Ada Lovelace · ada\.cram · Queue position 1/i)
    .waitFor();
  await queued
    .getByRole("article", { name: /estimate · incoming\/grace\.cram/i })
    .getByText(/Queue position 2/)
    .waitFor();
  const failure = page
    .getByRole("region", { name: "Needs you" })
    .getByRole("article", { name: /Ada Lovelace · ada\.cram/ });
  await failure.getByText("Missing programs: samtools", { exact: true }).waitFor();
  await failure
    .getByText("Install the missing programs in Installed programs, then run again.", { exact: true })
    .waitFor();
  assert.equal(
    await failure.getByRole("link", { name: "Open Installed programs" }).getAttribute("href"),
    "/next/programs"
  );
  const raw = failure.getByText(/\/fixture\/pixi install/);
  assert.equal(await raw.isVisible(), false);
  await failure.getByText("Technical details", { exact: true }).click();
  await raw.waitFor();

  const history = page.getByRole("region", { name: "History" });
  const pair = history.getByRole("listitem").filter({ hasText: /Ada Lovelace, Grace Hopper/ });
  await pair.getByText("Batch job · ada.cram · genomes/grace.cram").waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
  const previous = history.getByRole("listitem").filter({ hasText: /Quick coverage estimate for Grace Hopper/i });
  await previous.getByText("genomes/grace.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture path
  await assertMainFits(page);
  await previous.getByRole("link", { name: "View result" }).click();
  await page.getByRole("heading", { name: /Quick coverage estimate for Grace Hopper/i }).waitFor();
  await rail.getByText("ada.cram", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
  await page.getByText("Input paths", { exact: true }).click();
  await page.getByText(second, { exact: true }).waitFor();
});

test(
  "#2062: a saved variant job opens its existing reader instead of starting a new run",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const job = {
      id: "saved-variants",
      op: "vcf/export",
      status: "succeeded",
      created: "2026-01-01",
      result: { outputs: [{ path: "/fixture/reads_variants.sqlite", role: "variant_database" }] },
    };
    await page.route("**/v1/jobs/saved-variants", (route) => route.fulfill({ json: job }));
    await page.route("**/v1/jobs/saved-variants/variants?*", (route) =>
      route.fulfill({
        json: {
          rows: [{ chrom: "chr1", pos: 8, rsid: "rs2062", alt: "A".repeat(180) }],
        },
      })
    );
    await page.goto(`${url}/next/jobs/saved-variants`);
    assert.ok(!(await page.getByRole("link", { name: "Set up a new run" }).getAttribute("href")).includes("receipt="));
    await page.getByRole("link", { name: "Open saved tool result" }).click();
    await page.getByRole("cell", { name: "rs2062" }).waitFor(); // locator-guard: dynamic — fixture result value
    await page.reload();
    await page.getByRole("cell", { name: "rs2062" }).waitFor(); // locator-guard: dynamic — fixture result value
    await page.setViewportSize({ width: 390, height: 844 });
    const variantRows = page.getByRole("region", { name: "Variant rows" });
    await variantRows.focus();
    assert.ok(
      await variantRows.evaluate((rows) => {
        rows.scrollLeft = rows.scrollWidth;
        return rows.scrollLeft > 0;
      }),
      "The wide variant table scrolls inside its own region"
    );
    await assertMainFits(page);
  }
);

test(
  "#2009: a saved relatedness job compares three people with the expected family",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    const id = "saved-relatedness";
    const paths = ["/fixture/finch.cram", "/fixture/reed.cram", "/fixture/fern.cram"];
    const people = ["Morgan Finch", "Taylor Reed", "Casey Fern"].map((name, i) => ({
      id: `relative-${i}`,
      name,
      ...(i === 1 ? { sex_evidence: { value: "Female", method: "declared", confidence: "high", declared: true } } : {}),
      files: [
        {
          id: `genome-${i}`,
          name: paths[i].split("/").at(-1),
          path: paths[i],
          kind: "CRAM",
          size_bytes: 1000,
          status: "ready",
        },
      ],
    }));
    const job = {
      id,
      op: "ancestry/relate",
      kind: "job",
      status: "succeeded",
      created: "2026-12-05T15:02:00Z",
      finished: "2026-12-05T15:04:00Z",
      inputs: { paths },
      result: {
        metrics: { samples: 3, pairs: 3, flagged_pairs: 1 },
        outputs: [
          { path: "/fixture/relate.pairs.tsv", role: "relate_pairs", kind: "tsv" },
          { path: "/fixture/relate.samples.tsv", role: "relate_samples", kind: "tsv" },
          { path: "/fixture/relate.html", role: "somalier_report", kind: "html" },
        ],
      },
    };
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people, unassigned: [] } })
    );
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) =>
      route.fulfill({ json: { jobs: [job] } })
    );
    await page.route(`**/api/next/jobs/${id}?connect=1`, (route) => route.fulfill({ json: job }));
    await page.route(`**/api/next/jobs/${id}/outputs`, (route) =>
      route.fulfill({
        json: {
          files: job.result.outputs.map(({ path, ...file }, outputIndex) => ({
            ...file,
            name: path.split("/").at(-1),
            outputIndex,
            receipt: `file-${outputIndex}`,
            state: "available",
            viewable: true,
          })),
        },
      })
    );
    await page.route(`**/api/next/jobs/${id}/relatedness`, (route) =>
      route.fulfill({
        json: {
          pairs: [
            "sample_a\tsample_b\trelatedness\trelationship\tibs0\tibs2\tshared_sites\texpected_relatedness\tflagged",
            "sample-F\tsample-R\t0.506\tparent-child\t3\t12000\t18000\t0.5\tfalse",
            "sample-F\tsample-C\t0.128\tthird-degree\t987\t10000\t17000\t0.5\ttrue",
            "sample-R\tsample-C\t0.013\tunrelated\t2100\t9000\t16500\t\tfalse",
          ].join("\n"),
          samples: [
            "sample\tinput\tsex\trecorded_sex\tsuperpopulation\tsuperpopulation_probability\tdepth_mean\tsites_genotyped",
            `sample-F\t${paths[0]}\tFemale\tFemale\tEUR\t0.98\t31.2\t18500`,
            `sample-R\t${paths[1]}\tMale\tMale\tEUR\t0.96\t27.8\t18300`,
            `sample-C\t${paths[2]}\tFemale\t\tAMR\t0.72\t21.4\t17100`,
          ].join("\n"),
        },
      })
    );

    await page.goto(`${url}/next/jobs/${id}`);
    const result = page.getByRole("region", { name: "Relatedness estimates" });
    const rows = result.getByRole("region", { name: "Pair estimates" }).getByRole("row");
    const audited = rows.filter({ hasText: "Outside expected range" });
    await audited.getByText("Morgan Finch").waitFor(); // locator-guard: dynamic — fixture person name
    await audited.getByText("Casey Fern").waitFor(); // locator-guard: dynamic — fixture person name
    await audited.getByText("3rd degree").waitFor();
    await audited.getByRole("cell", { name: "17,000" }).waitFor(); // locator-guard: dynamic — formatted fixture measurement or count
    assert.equal(await rows.count(), 4);
    await rows.nth(1).getByText("Parent–child").waitFor();
    await rows.nth(1).getByText("Within expected range").waitFor();
    const samples = result.getByRole("region", { name: "Sample checks" });
    await samples
      .getByRole("row", { name: /Taylor Reed/ })
      .getByText("Differs from inferred sex")
      .waitFor();
    await samples
      .getByRole("row", { name: /Casey Fern/ })
      .getByText("Admixed American (AMR)")
      .waitFor();
    assert.equal(
      await result.getByRole("link", { name: "Ancestry & relatives" }).getAttribute("href"),
      "/next/learn/ancestry/relatives"
    );
    for (const name of ["relate.html", "relate.pairs.tsv"]) {
      const file = page.getByRole("listitem").filter({ hasText: name });
      await file.getByRole("button", { name: `View: ${name}`, exact: true }).waitFor();
      await file.getByLabel(`Actions for ${name}`, { exact: true }).click();
      await file.getByRole("button", { name: "Show in folder", exact: true }).waitFor();
    }

    const snapshots = fileURLToPath(new URL("../../../out/relatedness-results/", import.meta.url));
    if (page.context().browser().browserType().name() === "chromium") await mkdir(snapshots, { recursive: true });
    for (const width of [1440, 900]) {
      await page.setViewportSize({ width, height: 1200 });
      await assertMainFits(page);
      if (page.context().browser().browserType().name() === "chromium") {
        for (const colorScheme of ["light", "dark"]) {
          await page.emulateMedia({ colorScheme });
          await page.waitForFunction((theme) => document.documentElement.dataset.theme === theme, colorScheme);
          await page.screenshot({ path: `${snapshots}/${width}-${colorScheme}.png`, animations: "disabled" });
        }
      }
    }
    await page.goto(`${url}/next/people/${slugFor("relative-0")}`);
    const card = page.getByRole("listitem").filter({ hasText: "Input files: 3" });
    await card.getByText(/finch\.cram/).waitFor();
    await card.getByRole("link", { name: "View result" }).click();
    await result.getByText("Parent–child", { exact: true }).waitFor();

    await page.setViewportSize({ width: 390, height: 844 });
    const pair = result
      .getByRole("region", { name: "Pair estimates" })
      .getByRole("listitem")
      .filter({ hasText: "Parent–child" });
    await pair.getByRole("heading", { name: "Parent–child" }).waitFor();
    for (const value of [
      "sample-F",
      "sample-R",
      "0.506",
      "IBS0",
      "IBS2",
      "12,000",
      "18,000",
      "Within expected range",
    ]) {
      await pair.getByText(value, { exact: true }).waitFor();
    }
    await page.getByRole("link", { name: "Jobs", exact: true }).waitFor();
    await assertMainFits(page);
  }
);

test("#2062: report section disclaimers and advisories precede their findings", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  const endpoint = "**/v1/jobs/health-report";
  const reportDisclaimer = "Technical results are not a diagnosis.";
  const sections = {
    medication_review: {
      status: "completed",
      summary: "Medication review available.",
      disclaimer: "Never start, stop, or change medication without professional review.",
      findings: ["Example medication result."],
    },
    research_acmg: {
      status: "completed",
      summary: "Research classifications available.",
      disclaimer: "Automated ACMG classifications are for research only.",
      findings: ["Example ACMG result."],
    },
    mitochondrial: {
      status: "ok",
      summary: "Mitochondrial review available.",
      findings: ["Example mitochondrial result."],
      advisory:
        "Confirm detected variants in an accredited clinical laboratory. Heteroplasmy can differ between tissues.",
      warnings: [
        { code: "newer_attempt_failed", message: "The newer analysis failed; these findings are from an earlier run." },
      ],
    },
  };
  await page.route(endpoint, (route) =>
    route.fulfill({ json: { id: "health-report", op: "report/make", status: "succeeded" } })
  );
  await page.route(`${endpoint}/report?*`, (route) => {
    const selected = new URL(route.request().url()).searchParams.get("section");
    const summaries = Object.fromEntries(
      Object.entries(sections).map(([name, { status, summary }]) => [name, { status, summary }])
    );
    return route.fulfill({
      json: { disclaimer: reportDisclaimer, ...(selected ? sections[selected] : { sections: summaries }) },
    });
  });
  await page.goto(`${url}/next/task/personal-report?op=report%2Fmake&receipt=health-report`);
  const reader = page.getByRole("region", { name: "Read saved report" });
  for (const [label, section, notices] of [
    [/^Medication review/i, sections.medication_review, [sections.medication_review.disclaimer]],
    [/^Research acmg/i, sections.research_acmg, [sections.research_acmg.disclaimer]],
    [
      /^Mitochondrial/i,
      sections.mitochondrial,
      [sections.mitochondrial.advisory, sections.mitochondrial.warnings[0].message],
    ],
  ]) {
    await reader.getByRole("button", { name: label }).click();
    await reader.getByText(section.findings[0], { exact: true }).waitFor();
    const contents = await reader.innerText();
    assert.ok(contents.includes(reportDisclaimer));
    for (const notice of notices) {
      assert.equal(await reader.getByText(notice, { exact: true }).count(), 1);
      assert.ok(contents.indexOf(notice) < contents.indexOf(section.findings[0]));
    }
  }
});

test(
  "#1992: a saved export reloads with its person, recorded formats and scoped reveal",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const source = "/data/Ada/example.vcf.gz";
    const sourceReceipt = { id: "source", name: "example.vcf.gz", receipt: "fixture-source-receipt" };
    const kitName = "example_CombinedKit.txt";
    let personSafe = true;
    let listed = true;
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({
        json: {
          people: listed
            ? [
                {
                  id: "ada",
                  name: "Ada",
                  files: [
                    {
                      id: "source",
                      location: source,
                      name: "example.vcf.gz",
                      kind: "VCF",
                      build: "hg38",
                      size_bytes: 300,
                      status: "ready",
                    },
                  ],
                },
              ]
            : [],
          unassigned: [
            {
              id: "kit",
              name: kitName,
              kind: "RAW",
              size_bytes: 20,
              status: "ready",
              job: "saved-export",
              source_ids: ["source"],
              sources_complete: true,
              person_sources_complete: personSafe,
            },
          ],
        },
      })
    );
    const job = {
      id: "saved-export",
      op: "microarray/make",
      status: "succeeded",
      created: "2026-01-01",
      finished: "2026-01-01T00:01:00Z",
      result: {
        inputs: [{ path: source, role: "input" }],
        outputs: [
          { path: `/data/wgse/${kitName}`, role: "combined_kit" },
          { path: "/data/wgse/kit_MyHeritage.csv.gz", role: "vendor_kit" },
          { path: "/data/wgse/audit.json", role: "chm13_report" },
          { path: "/data/wgse/intermediate.txt", role: "combined_kit_hg19" },
        ],
      },
    };
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
    await page.route("**/api/next/jobs/saved-export?connect=1", (route) => route.fulfill({ json: job }));
    let state = "available";
    let verified = sourceReceipt;
    await page.route("**/api/next/jobs/saved-export/outputs", (route) =>
      route.fulfill({
        json: {
          source: verified,
          folderReceipt: state === "available" ? "fixture-receipt" : undefined,
          files: [
            { name: kitName, role: "combined_kit", receipt: "fixture-receipt", state, size_bytes: 240 },
            {
              name: "kit_MyHeritage.csv.gz",
              role: "vendor_kit",
              format: "MyHeritage_V2",
              state: "available",
              size_bytes: 1,
            },
            { name: "not-a-kit_MyHeritage.txt", role: "diagnostics", state: "available" },
          ],
        },
      })
    );
    await page.route("**/api/next/jobs/saved-export/outputs/fixture-receipt/reveal", (route) =>
      route.fulfill({ status: 409, json: { error: "This output receipt is stale." } })
    );
    let reuseRequests = 0;
    await page.route("**/api/next/jobs/saved-export/source/fixture-source-receipt/reuse", (route) => {
      if (route.request().method() !== "POST") return route.fulfill({ status: 405 });
      reuseRequests++;
      return route.fulfill({ json: { path: source } });
    });
    await page.route("**/api/next/jobs/saved-export/provenance", (route) =>
      route.fulfill({ json: { provenance: { tools: { bcftools: "fixture-version" } } } })
    );
    const outbound = [];
    page.on("request", (request) => {
      if (!request.url().startsWith(`${url}/`)) outbound.push(request.url());
    });
    await page.goto(`${url}/next/jobs/saved-export`);
    const heading = page.getByRole("heading", { name: "Microarray files for Ada are ready" });
    await heading.waitFor();
    await page.reload();
    await heading.waitFor();
    await page.getByText(/^2 microarray files saved\./).waitFor();
    const outputs = page.getByRole("region", { name: "Files made" });
    await outputs
      .getByRole("listitem")
      .filter({ hasText: kitName })
      .getByText(/\b240 bytes$/)
      .waitFor();
    await outputs
      .getByRole("listitem")
      .filter({ hasText: "kit_MyHeritage.csv.gz" })
      .getByText(/\b1 byte$/)
      .waitFor();
    assert.equal(reuseRequests, 0);
    const instructions = page.getByRole("region", { name: "What to do next" });
    await instructions.getByRole("heading", { name: "GEDmatch" }).waitFor();
    await instructions.getByRole("heading", { name: "MyHeritage format" }).waitFor();
    await instructions.getByText(/plain-text file example_CombinedKit\.txt/).waitFor();
    await outputs.getByText(/tables of genetic markers.*limited overlap can affect matches/i).waitFor();
    const kitTerm = outputs.getByRole("button", { name: "Microarray file", exact: true });
    await kitTerm.click();
    const kitTooltip = outputs.getByRole("tooltip");
    await kitTooltip.waitFor();
    assert.match(await kitTooltip.innerText(), /selected marker genotypes/i);
    await page.keyboard.press("Escape");
    await kitTooltip.waitFor({ state: "hidden" });
    assert.equal(
      await outputs.getByRole("link", { name: "Microarray exports and their limits" }).getAttribute("href"),
      "/next/learn/files/kits"
    );
    assert.equal(await instructions.getByText("not-a-kit_MyHeritage.txt").count(), 0); // locator-guard: dynamic — fixture filename
    assert.equal(await page.getByText("fixture-version").count(), 0); // locator-guard: dynamic — fixture metadata
    assert.equal(await page.getByRole("link", { name: "Back to Ada" }).count(), 0);
    assert.equal(
      await page.getByRole("banner").getByRole("link", { name: "Jobs", exact: true }).getAttribute("href"),
      "/next/jobs"
    );
    await page
      .getByRole("region", { name: "How it went" })
      .getByText("Made from example.vcf.gz (VCF, hg38).")
      .waitFor();
    // #2907 D4: microarray's saved-format heading keeps status/time in the outcome instead.
    const kitOutcome = page.getByRole("region", { name: "How it went", exact: true });
    assert.equal(await kitOutcome.getByText("Finished", { exact: true }).count(), 1);
    assert.equal(await kitOutcome.locator(`time[datetime="${job.finished}"]`).count(), 1);
    assert.equal(await page.locator(".heading time").count(), 0);
    assert.doesNotMatch(await page.getByRole("main").innerText(), /\{\{/);
    assert.ok(
      await page
        .locator("main a[href]")
        .evaluateAll((links) => links.every((link) => link.getAttribute("href").startsWith("/next/")))
    );
    await page.getByText("Run details and provenance").click();
    await page.getByText("fixture-version").waitFor(); // locator-guard: dynamic — fixture metadata
    await page.getByRole("button", { name: "Open output folder", exact: true }).press("Enter");
    await page
      .getByRole("alert")
      .getByText(/receipt changed/)
      .waitFor();
    state = "missing";
    await page.getByRole("button", { name: "Refresh files" }).click();
    await page.getByText("Moved or deleted").waitFor();
    assert.equal(await instructions.getByRole("heading", { name: "GEDmatch" }).count(), 0);
    await page.getByRole("link", { name: "Make files for another site" }).click();
    await page.getByRole("region", { name: "Source file" }).getByText("example.vcf.gz", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    assert.equal(reuseRequests, 1);
    verified = undefined;
    await page.goto(`${url}/next/jobs/saved-export`);
    await page.getByText("Moved or deleted").waitFor();
    await page.getByRole("heading", { name: "Microarray files are ready", exact: true }).waitFor();
    assert.equal(await page.getByRole("link", { name: "Back to Ada" }).count(), 0);
    assert.equal(
      await page.getByRole("link", { name: "Make files for another site" }).getAttribute("href"),
      "/next/task/microarray"
    );
    verified = sourceReceipt;
    personSafe = false;
    await page.reload();
    await page.getByText("Moved or deleted").waitFor();
    await page.getByRole("heading", { name: "Microarray files are ready", exact: true }).waitFor();
    assert.equal(await page.getByRole("link", { name: "Back to Ada" }).count(), 0);
    listed = false;
    await page.reload();
    await page.getByText("Moved or deleted").waitFor();
    const newExport = page.getByRole("link", { name: "Make files for another site" });
    assert.equal(await newExport.getAttribute("href"), "/next/task/microarray");
    await newExport.click();
    await page.waitForURL(/\/next\/task\/microarray$/);
    assert.equal(await page.getByRole("textbox", { name: "Made from" }).inputValue(), source);
    assert.equal(reuseRequests, 2);
    assert.deepEqual(outbound, []);
  }
);

test("#2785: a job result opened first renders glossary term labels without visiting Learn", async (t) => {
  const { page, url } = await openBrowser(t);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const kitName = "example_CombinedKit.txt";
  const job = {
    id: "first-render-export",
    op: "microarray/make",
    status: "succeeded",
    created: "2026-01-01",
    result: { outputs: [{ path: `/data/wgse/${kitName}`, role: "combined_kit" }] },
  };
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
  await page.route("**/api/next/jobs/first-render-export?connect=1", (route) => route.fulfill({ json: job }));
  await page.route("**/api/next/jobs/first-render-export/outputs", (route) =>
    route.fulfill({
      json: { files: [{ name: kitName, role: "combined_kit", state: "available", size_bytes: 240 }] },
    })
  );
  await page.goto(`${url}/next/jobs/first-render-export`);
  const outputs = page.getByRole("region", { name: "Files made" });
  const kitTerm = outputs.getByRole("button", { name: "Microarray file", exact: true });
  await kitTerm.click();
  assert.match(await outputs.getByRole("tooltip").innerText(), /selected marker genotypes/i);
  assert.doesNotMatch(await page.getByRole("main").innerText(), /next\.learn\.glossary\./);
});

test(
  "#2053: the Jobs timeline keeps later polled steps and ignores a slow stale snapshot",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.clock.install();
    const original = {
      id: "realign-fixture",
      op: "reads/realign",
      status: "running",
      created: "2026-01-01",
      progress: { step: "extract", step_status: "running" },
      output_count: 0,
    };
    let jobs = [original];
    let holdNext = false;
    const streamOpened = Promise.withResolvers();
    const snapshotStarted = Promise.withResolvers();
    const releaseSnapshot = Promise.withResolvers();
    const releaseStream = Promise.withResolvers();
    t.after(() => {
      releaseStream.resolve();
      releaseSnapshot.resolve();
    });
    await page.route("**/v1/jobs?detail=1", async (route) => {
      const snapshot = jobs;
      if (holdNext) {
        holdNext = false;
        snapshotStarted.resolve();
        await releaseSnapshot.promise;
      }
      return route.fulfill({ json: { jobs: snapshot } });
    });
    const events = "**/v1/jobs/realign-fixture/events";
    await page.route(events, (route) => route.fulfill({ contentType: "text/event-stream", body: "" }));
    await page.route(
      events,
      async (route) => {
        streamOpened.resolve();
        await releaseStream.promise;
        return route.fulfill({
          contentType: "text/event-stream",
          body: 'id: 5\nevent: progress\ndata: {"step":"extract","step_status":"succeeded"}\n\n',
        });
      },
      { times: 1 }
    );
    await page.goto(`${url}/next/jobs`);
    const timeline = page.getByRole("list", { name: "Reported steps for Realign genome" });
    await timeline.getByText("· Started", { exact: true }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
    await streamOpened.promise;
    jobs = [original, { id: "queued", op: "reads/sort", status: "queued", created: "2026-01-01" }];
    holdNext = true;
    await page.clock.fastForward(5000);
    await snapshotStarted.promise;
    releaseStream.resolve();
    await timeline.getByText("· Done", { exact: true }).waitFor(); // locator-guard: dynamic — assembled from fixture values and UI strings
    jobs = [{ ...original, progress: { step: "extract", step_status: "succeeded" } }];
    releaseSnapshot.resolve();
    await page
      .getByRole("region", { name: "Queued", exact: true })
      .getByText("Sort alignment", { exact: true })
      .waitFor();
    assert.equal(await timeline.getByText("· Started", { exact: true }).count(), 0); // locator-guard: dynamic — assembled from fixture values and UI strings

    jobs = [{ ...original, progress: { step: "align", step_status: "succeeded" } }];
    await page.clock.fastForward(5000);
    await timeline.getByText("Align reads").waitFor();
    jobs = [{ ...original, status: "succeeded", progress: { step: "index", step_status: "succeeded" } }];
    await page.route("**/v1/jobs/realign-fixture", (route) => route.fulfill({ json: jobs[0] }));
    await page.clock.fastForward(5000);
    await page.getByRole("region", { name: "History" }).getByRole("link", { name: "View result" }).click();
    await page.getByText("Reported steps", { exact: true }).click();
    const completed = page.getByRole("list", { name: "Reported steps for Realign genome" });
    await completed.waitFor();
    assert.deepEqual(
      (await completed.getByRole("listitem").allTextContents()).map((line) => line.trim()),
      ["Extract reads · Done", "Align reads · Done", "Index alignment · Done"]
    );
  }
);

test(
  "Jobs reorders a snapshot-seeded step on replay and ignores repeated events on reconnect",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const job = {
      id: "realign-replay",
      op: "reads/realign",
      status: "running",
      created: "2026-01-01",
      output_count: 0,
    };
    let progress = { step: "align", step_status: "running" };
    let reconnect = false;
    const replay = Promise.withResolvers();
    t.after(() => replay.resolve());
    const frame = (id, step, status) =>
      `id: ${id}\nevent: progress\ndata: ${JSON.stringify({ step, step_status: status })}\n\n`;
    const extractStarted = frame(3, "extract", "running");
    const events = "**/v1/jobs/realign-replay/events";
    await page.route("**/v1/jobs?detail=1", (route) => route.fulfill({ json: { jobs: [{ ...job, progress }] } }));
    await page.route(events, (route) => {
      if (!reconnect) return route.fulfill({ contentType: "text/event-stream", body: "" });
      progress = { step: "index", step_status: "succeeded" };
      return route.fulfill({
        contentType: "text/event-stream",
        body: extractStarted + frame(10, "index", "running") + frame(11, "index", "succeeded"),
      });
    });
    await page.route(
      events,
      async (route) => {
        await replay.promise;
        progress = { step: "index", step_status: "running" };
        return route.fulfill({
          contentType: "text/event-stream",
          body:
            extractStarted +
            frame(4, "extract", "succeeded") +
            frame(7, "align", "running") +
            frame(8, "align", "succeeded") +
            frame(10, "index", "running"),
        });
      },
      { times: 1 }
    );
    await page.goto(`${url}/next/jobs`);
    const steps = page.getByRole("list", { name: "Reported steps for Realign genome" }).getByRole("listitem");
    await steps.filter({ hasText: "Align reads · Started" }).waitFor();
    replay.resolve();
    await steps.filter({ hasText: "Index alignment · Started" }).waitFor();
    assert.deepEqual(
      (await steps.allTextContents()).map((line) => line.trim()),
      ["Extract reads · Done", "Align reads · Done", "Index alignment · Started"]
    );

    await page.getByRole("link", { name: "Review states" }).click();
    await steps.first().waitFor({ state: "hidden" });
    reconnect = true;
    await page.getByRole("navigation").getByRole("link", { name: /^Jobs/ }).click();
    await steps.filter({ hasText: "Index alignment · Done" }).waitFor();
    assert.deepEqual(
      (await steps.allTextContents()).map((line) => line.trim()),
      ["Extract reads · Done", "Align reads · Done", "Index alignment · Done"]
    );
  }
);

test(
  "#2053: a rejected resend permits another folder with the same ID and keeps the original in History",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const original = {
      id: "original",
      op: "reads/sort",
      status: "failed",
      created: "2026-01-01",
      output_count: 0,
      error: { code: "estimated_disk_shortfall", message: "Not enough space." },
    };
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let jobs = [original];
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
    const attempts = [];
    const release = Promise.withResolvers();
    t.after(() => release.resolve());
    await page.route("**/v1/jobs/original/alternate-output", async (route) => {
      const request = route.request();
      const id = request.headers()["x-wgse-job-id"];
      attempts.push({ id, body: request.postDataJSON() });
      if (attempts.length === 1) {
        await release.promise;
        return route.abort();
      }
      if (attempts.length === 2) {
        return route.fulfill({
          status: 409,
          json: {
            error: {
              code: "output_folder_not_empty",
              message: "Choose an empty or new output folder.",
            },
          },
        });
      }
      const replacement = { ...original, id, status: "queued", error: undefined, rerun_of: original.id };
      jobs = [original, replacement];
      return route.fulfill({ status: 202, json: replacement });
    });
    await page.route("**/api/next/jobs/*?connect=1", (route) =>
      route.request().url().includes("/jobs/original?")
        ? route.fulfill({ json: original })
        : route.fulfill({ status: 404, json: { error: { code: "unknown_job" } } })
    );
    let blockAlternateResend = false;
    await page.route("**/v1/jobs/original/alternate-output?check=1", (route) => {
      if (blockAlternateResend) {
        return route.fulfill({
          json: {
            ready: false,
            diagnostics: [{ code: "reference_missing", message: "Reference FASTA missing." }],
          },
        });
      }
      const rejected = route.request().postDataJSON().outdir === "/fixtures/still-full";
      return route.fulfill({
        json: {
          ready: true,
          diagnostics: rejected
            ? [{ code: "estimated_disk_shortfall", message: "The alternate disk is also full." }]
            : [],
        },
      });
    });
    await page.goto(`${url}/next/jobs`);
    await page.getByRole("button", { name: "Choose another output folder" }).click();
    const recovery = page.getByRole("form", { name: "Choose another output folder" });
    const field = recovery.getByLabel("Output folder");
    await field.fill("/fixtures/still-full");
    await recovery.getByRole("button", { name: "Check folder" }).click();
    await recovery.getByText("The alternate disk is also full.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(await recovery.getByRole("button", { name: "Start in this folder" }).count(), 0);
    await field.fill("/fixtures/alternate");
    await recovery.getByRole("button", { name: "Check folder" }).click();
    await recovery
      .getByRole("status")
      .getByText("Input checks passed. Paths are checked again when the job runs.")
      .waitFor();
    await recovery.getByRole("button", { name: "Start in this folder" }).click();
    await recovery.getByText("Starting job…").waitFor();
    await page.getByRole("link", { name: "View job", exact: true }).click();
    await page.getByText(/Check the alternate output attempt/).waitFor();
    assert.equal(await page.getByRole("button", { name: "Run again", exact: true }).isDisabled(), true);
    await recovery.waitFor({ state: "hidden" });
    release.resolve();
    await page.getByRole("navigation").getByRole("link", { name: /^Jobs/ }).click();
    await recovery.getByRole("button", { name: "Try again" }).waitFor();
    assert.equal(await recovery.getByLabel("Output folder").inputValue(), "/fixtures/alternate");
    blockAlternateResend = true;
    await recovery.getByRole("button", { name: "Try again" }).click();
    await recovery.getByText("Reference FASTA missing.").waitFor(); // locator-guard: dynamic — mocked diagnostic or log line
    assert.equal(attempts.length, 1);
    assert.equal(await recovery.getByRole("button", { name: "Find submitted job" }).isDisabled(), false);
    blockAlternateResend = false;
    await recovery.getByRole("button", { name: "Try again" }).click();
    await recovery.getByRole("alert").getByText("Choose an empty or new output folder.").waitFor(); // locator-guard: dynamic — mocked output-folder diagnostic
    await recovery.getByRole("button", { name: "Find submitted job" }).click();
    await recovery.getByRole("alert").getByText("Choose an empty or new output folder.").waitFor(); // locator-guard: dynamic — mocked output-folder diagnostic
    await recovery.getByRole("button", { name: "Close" }).click();
    await recovery.waitFor({ state: "hidden" });
    assert.equal(await page.getByRole("button", { name: "Run again", exact: true }).isDisabled(), true);
    await page.getByRole("button", { name: "Continue output recovery" }).click();
    await field.fill("/fixtures/fresh");
    assert.equal(await recovery.getByRole("button", { name: "Start in this folder" }).count(), 0);
    await recovery.getByRole("button", { name: "Check folder" }).click();
    await recovery.getByRole("button", { name: "Start in this folder" }).click();
    const history = page.getByRole("region", { name: "History" });
    const result = await history.getByRole("link", { name: "View new job" }).getAttribute("href");
    assert.equal(attempts.length, 3);
    assert.ok(attempts[0].id && attempts[0].id !== original.id);
    assert.deepEqual(attempts[0], attempts[1]);
    assert.deepEqual(attempts[1].body, { outdir: "/fixtures/alternate" });
    assert.deepEqual(attempts[2], { id: attempts[0].id, body: { outdir: "/fixtures/fresh" } });
    assert.equal(result, `/next/jobs/${attempts[0].id.slice(0, 8)}`);
    await page.reload();
    const originalRow = history.getByRole("listitem").filter({
      has: page.getByRole("link", { name: "View new job", exact: true }),
    });
    await originalRow.getByText("There may not be enough free space", { exact: true }).waitFor();
    assert.equal(await page.getByRole("region", { name: "Needs you" }).getByRole("article").count(), 0);
    const originalJob = originalRow.getByRole("link", { name: /^View job:/ });
    assert.equal(await originalJob.getAttribute("href"), "/next/jobs/original");
    await originalJob.click();
    await page.getByText("Technical details", { exact: true }).click();
    await page.getByText(/Not enough space\./).waitFor();
  }
);

test(
  "#2053: a pre-dispatch 503 leaves rerun retryable and Jobs surfaces the reported repair",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    await page.route("**/api/next/jobs?*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "failed",
              op: "call/small",
              status: "failed",
              created: "2026-01-01",
              output_count: 0,
              error: { code: "index_missing", repair_op: "reads/index" },
            },
          ],
        },
      })
    );
    await page.route("**/v1/jobs/failed/rerun", (route) => route.fulfill({ status: 202, json: { id: "replacement" } }));
    await page.route(
      "**/v1/jobs/failed/rerun",
      (route) => route.fulfill({ status: 503, json: { error: { code: "job_server_unavailable" } } }),
      { times: 1 }
    );
    await page.goto(`${url}/next/jobs`);
    const card = page.getByRole("region", { name: "Needs you" });
    await card.getByText("Variant calling", { exact: true }).waitFor();
    assert.equal(await card.getByText("call/small", { exact: true }).count(), 0); // locator-guard: dynamic — fixture result value
    assert.match(
      await card.getByRole("link", { name: "Open index repair", exact: true }).getAttribute("href"),
      /op=reads%2Findex/
    );
    const rerun = card.getByRole("button", { name: "Run again", exact: true });
    await rerun.click();
    await page
      .getByRole("alert")
      .getByText(/can’t run jobs right now/)
      .waitFor();
    await rerun.click();
    await page.getByText("Queued the new job.").waitFor();
  }
);

test(
  "#2223: rerunning a job with online-only input prompts for confirmation and retries with allowOnlineOnly",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const digest = "c".repeat(64);
    const bodies = [];
    await page.route("**/api/next/jobs?*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "cloud-failed",
              op: "inspect",
              status: "failed",
              created: "2026-01-01",
              output_count: 0,
              error: { code: "failed", message: "Stopped." },
            },
          ],
        },
      })
    );
    await page.route("**/v1/jobs/cloud-failed/rerun", async (route) => {
      const body = route.request().postDataJSON();
      bodies.push(body);
      if (body.allowOnlineOnly !== true) {
        await route.fulfill({
          status: 409,
          json: {
            error: {
              code: "file_online_only",
              message: "Make cloud.bam available on this device first.",
            },
            online_only: { files: ["cloud.bam"], digest },
          },
        });
        return;
      }
      await route.fulfill({ status: 202, json: { id: "cloud-rerun-2", rerun_of: "cloud-failed" } });
    });
    await page.goto(`${url}/next/jobs`);
    const card = page.getByRole("region", { name: "Needs you" });
    await card.getByRole("button", { name: "Run again", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/cloud\.bam/).waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await page.getByText("Queued the new job.").waitFor();
    assert.deepEqual(bodies, [{ resume: false }, { resume: false, allowOnlineOnly: true, onlineOnlyDigest: digest }]);
  }
);

test(
  "#2375: a rerun whose online-only files changed after approval asks again with the new list",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const shown = "a".repeat(64);
    const current = "b".repeat(64);
    const bodies = [];
    await page.route("**/api/next/jobs?*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "cloud-failed",
              op: "inspect",
              status: "failed",
              created: "2026-01-01",
              output_count: 0,
              error: { code: "failed", message: "Stopped." },
            },
          ],
        },
      })
    );
    await page.route("**/v1/jobs/cloud-failed/rerun", async (route) => {
      const body = route.request().postDataJSON();
      bodies.push(body);
      if (body.onlineOnlyDigest === current) {
        await route.fulfill({ status: 202, json: { id: "cloud-rerun-2", rerun_of: "cloud-failed" } });
        return;
      }
      // The index went online-only after the person approved the BAM alone.
      const files = body.onlineOnlyDigest === shown ? ["cloud.bam", "cloud.bam.bai"] : ["cloud.bam"];
      await route.fulfill({
        status: 409,
        json: {
          error: { code: "file_online_only", message: `Make ${files.join(", ")} available on this device first.` },
          online_only: { files, digest: body.onlineOnlyDigest === shown ? current : shown },
        },
      });
    });
    await page.goto(`${url}/next/jobs`);
    const card = page.getByRole("region", { name: "Needs you" });
    await card.getByRole("button", { name: "Run again", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/cloud\.bam/).waitFor();
    const changed = dialog.getByText(
      "The online-only files or the unconfirmed reference changed since you approved them. Review them again."
    );
    assert.equal(await changed.count(), 0);
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await dialog.getByText(/cloud\.bam\.bai/).waitFor();
    // #2411: the dialog shown again says why.
    await changed.waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await page.getByText("Queued the new job.").waitFor();
    assert.deepEqual(bodies, [
      { resume: false },
      { resume: false, allowOnlineOnly: true, onlineOnlyDigest: shown },
      { resume: false, allowOnlineOnly: true, onlineOnlyDigest: current },
    ]);
  }
);

test(
  "#2411: a rerun's online-only dialog names the unconfirmed reference its approval also covers",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const digest = "c".repeat(64);
    const bodies = [];
    await page.route("**/api/next/jobs?*", (route) =>
      route.fulfill({
        json: {
          jobs: [
            {
              id: "cloud-failed",
              op: "reads/convert",
              status: "failed",
              created: "2026-01-01",
              output_count: 0,
              error: { code: "failed", message: "Stopped." },
            },
          ],
        },
      })
    );
    await page.route("**/v1/jobs/cloud-failed/rerun", async (route) => {
      const body = route.request().postDataJSON();
      bodies.push(body);
      if (body.onlineOnlyDigest === digest) {
        await route.fulfill({ status: 202, json: { id: "cloud-rerun", rerun_of: "cloud-failed" } });
        return;
      }
      await route.fulfill({
        status: 409,
        json: {
          error: {
            code: "file_online_only",
            message:
              "Make cloud.bam.bai available on this device first. manifest.json is over 8 MiB, so the reference FASTA this job uses can't be confirmed.",
          },
          online_only: { files: ["cloud.bam.bai"], references: ["manifest.json"], digest },
        },
      });
    });
    await page.goto(`${url}/next/jobs`);
    const card = page.getByRole("region", { name: "Needs you" });
    await card.getByRole("button", { name: "Run again", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await dialog.getByText(/cloud\.bam\.bai/).waitFor();
    await dialog
      .getByText(
        "This job's reference FASTA couldn't be confirmed because of manifest.json. Continuing approves it too, and your cloud storage may download it."
      )
      .waitFor();
    await dialog.getByRole("button", { name: "Download and continue" }).click();
    await page.getByText("Queued the new job.").waitFor();
    assert.deepEqual(bodies, [{ resume: false }, { resume: false, allowOnlineOnly: true, onlineOnlyDigest: digest }]);
  }
);

test(
  "#2223: rerunning a job needing both download consent and online-only confirmation finishes without looping",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const makeJob = (id, extra = {}) => ({
      id,
      op: "health/pgs",
      status: "failed",
      created: "2026-01-01T04:21:00Z",
      kind: "job",
      output_count: 0,
      review_download: true,
      error: {
        code: "public_data_missing",
        message: "Missing public reference data: PGS Catalog metadata for PGS000297.",
      },
      inputs: { paths: ["/fixtures/cloud.vcf.gz"], sample_selected: false },
      ...extra,
    });
    const jobs = [
      makeJob("pgs-cloud-jobs"),
      makeJob("pgs-cloud-result"),
      makeJob("pgs-cloud-person", { origin: { surface: "person", people: ["ada"] } }),
    ];
    const onlineOnlyDigest = "d".repeat(64);
    const bodiesByJob = new Map();
    const pendingTickets = new Map();
    let ticketSeq = 0;

    await page.route(/\/v1\/library(?:\?|$)/, (route) =>
      route.fulfill({
        json: {
          people: [
            {
              id: "ada",
              name: "Ada",
              files: [
                {
                  id: "variants",
                  name: "cloud.vcf.gz",
                  kind: "VCF",
                  status: "ready",
                  size_bytes: 120_000_000,
                  location: "/fixtures/cloud.vcf.gz",
                },
              ],
            },
          ],
          unassigned: [],
        },
      })
    );
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { dismissedJobIDs: [], network: { mode: "full", consent: "accepted" } } })
    );
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.route(/\/api\/next\/jobs\/([^/?]+)\?connect=1$/, (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1));
      const found = jobs.find((job) => job.id === id);
      return found ? route.fulfill({ json: found }) : route.fulfill({ status: 404, json: {} });
    });
    await page.route(/\/v1\/jobs\/([^/?]+)\/rerun$/, async (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-2));
      const body = route.request().postDataJSON();
      const recorded = bodiesByJob.get(id) ?? [];
      recorded.push(body);
      bodiesByJob.set(id, recorded);
      const tickets = pendingTickets.get(id) ?? new Set();
      pendingTickets.set(id, tickets);
      const approved = typeof body.approval === "string" && tickets.has(body.approval);
      if (typeof body.approval === "string") tickets.delete(body.approval);
      if (!approved) {
        const approval = `approval-${++ticketSeq}`;
        tickets.add(approval);
        await route.fulfill({
          status: 409,
          json: {
            error: { code: "job_network_consent_required" },
            consent: {
              mode: "full",
              approval,
              origins: ["https://www.pgscatalog.org"],
              files: ["PGS000297.json"],
              folders: ["/fixtures/catalog"],
            },
          },
        });
        return;
      }
      if (body.allowOnlineOnly !== true) {
        await route.fulfill({
          status: 409,
          json: {
            error: {
              code: "file_online_only",
              message: "Make cloud.vcf.gz available on this device first.",
            },
            online_only: { files: ["cloud.vcf.gz"], digest: onlineOnlyDigest },
          },
        });
        return;
      }
      const next = {
        id: `${id}-rerun`,
        op: "health/pgs",
        status: "succeeded",
        created: "2026-01-01T04:26:00Z",
        rerun_of: id,
        kind: "job",
        output_count: 1,
      };
      jobs.push(next);
      await route.fulfill({ status: 202, json: next });
    });

    async function completeConsentThenOnlineOnlyThenConsent(trigger, firstTicket, secondTicket) {
      await trigger.click();
      const consent = page.getByRole("dialog", { name: "Review download and run again" });
      await consent.getByText("https://www.pgscatalog.org").waitFor(); // locator-guard: dynamic — runtime URL
      await consent.getByRole("button", { name: "Allow download and run again" }).click();
      const online = page.getByRole("dialog", { name: "Download online-only file?" });
      await online.getByText(/cloud\.vcf\.gz/).waitFor();
      await online.getByRole("button", { name: "Download and continue" }).click();
      await consent.getByText("https://www.pgscatalog.org").waitFor(); // locator-guard: dynamic — runtime URL
      await consent.getByRole("button", { name: "Allow download and run again" }).click();
      return [
        { resume: false, review: true },
        { resume: false, approval: firstTicket, review: true },
        { resume: false, approval: firstTicket, review: true, allowOnlineOnly: true, onlineOnlyDigest },
        { resume: false, approval: secondTicket, review: true, allowOnlineOnly: true, onlineOnlyDigest },
      ];
    }

    // 1. JobsPage
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const attention = page.getByRole("region", { name: "Needs you" });
    const jobsCard = attention
      .getByRole("article")
      .filter({ has: page.locator('a[href="/next/jobs/pgs-cloud-jobs"]') });
    const expectedJobs = await completeConsentThenOnlineOnlyThenConsent(
      jobsCard.getByRole("button", { name: "Review download and run again" }),
      "approval-1",
      "approval-2"
    );
    await page.getByText("Queued the new job.").waitFor();
    assert.deepEqual(bodiesByJob.get("pgs-cloud-jobs"), expectedJobs);

    // 2. JobResult
    await page.goto(`${url}/next/jobs/pgs-cloud-result`, { waitUntil: "domcontentloaded" });
    const expectedResult = await completeConsentThenOnlineOnlyThenConsent(
      page.getByRole("button", { name: "Review download and run again" }),
      "approval-3",
      "approval-4"
    );
    await page.waitForURL(/\/next\/jobs\/pgs-cloud-result-rerun$/);
    assert.deepEqual(bodiesByJob.get("pgs-cloud-result"), expectedResult);

    // 3. PersonJobFailure
    await page.goto(`${url}/next/people/ada-${slugFor("ada")}`, { waitUntil: "domcontentloaded" });
    const banner = page.getByRole("complementary", { name: "Job needs attention" });
    const expectedPerson = await completeConsentThenOnlineOnlyThenConsent(
      banner.getByRole("button", { name: "Review download and run again" }),
      "approval-5",
      "approval-6"
    );
    await banner.waitFor({ state: "hidden" });
    assert.deepEqual(bodiesByJob.get("pgs-cloud-person"), expectedPerson);
  }
);

test(
  "A rerun stays reserved across navigation until the accepted attempt is listed",
  { timeout: 30_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const original = {
      id: "interrupted",
      op: "reads/realign",
      status: "interrupted",
      created: "2026-01-01",
      supports_step_resume: true,
      output_count: 0,
    };
    let jobs = [original];
    let attempts = 0;
    let holdListing = false;
    const sent = Promise.withResolvers();
    const release = Promise.withResolvers();
    const successSent = Promise.withResolvers();
    const releaseSuccess = Promise.withResolvers();
    const listingStarted = Promise.withResolvers();
    const releaseListing = Promise.withResolvers();
    t.after(() => {
      release.resolve();
      releaseSuccess.resolve();
      releaseListing.resolve();
    });
    await page.route("**/api/next/jobs?*", async (route) => {
      const snapshot = jobs;
      if (holdListing) {
        listingStarted.resolve();
        await releaseListing.promise;
      }
      return route.fulfill({ json: { jobs: snapshot } });
    });
    await page.route("**/api/next/jobs/interrupted?connect=1", (route) => route.fulfill({ json: original }));
    await page.route("**/v1/jobs/interrupted/rerun", async (route) => {
      attempts++;
      if (attempts === 1) {
        sent.resolve();
        await release.promise;
        return route.fulfill({ status: 503, json: { error: { code: "job_server_unavailable" } } });
      }
      successSent.resolve();
      await releaseSuccess.promise;
      const child = { ...original, id: "replacement", status: "queued", rerun_of: original.id };
      jobs = [original, child];
      holdListing = true;
      return route.fulfill({ status: 202, json: child });
    });
    await page.goto(`${url}/next/jobs`);
    const card = page.getByRole("region", { name: "Needs you" });
    const resume = card.getByRole("button", { name: "Resume", exact: true });
    const back = page.getByRole("banner").getByRole("link", { name: "Jobs", exact: true });
    const resultRerun = page.getByRole("button", { name: "Run again", exact: true });
    await resume.click();
    await sent.promise;
    await card.getByRole("link", { name: "View job", exact: true }).click();
    await page.getByText("Sending rerun request…").waitFor();
    assert.equal(await resultRerun.isDisabled(), true);
    await back.click();
    await card.getByText("Sending rerun request…").waitFor();
    assert.equal(await resume.count(), 0);
    assert.equal(await card.getByRole("button", { name: "Choose another output folder" }).isDisabled(), true);
    assert.equal(attempts, 1);

    release.resolve();
    await resume.waitFor();
    await card.getByRole("link", { name: "View job", exact: true }).click();
    await resultRerun.click();
    await successSent.promise;
    await back.click();
    await card.getByText("Sending rerun request…").waitFor();
    releaseSuccess.resolve();
    await listingStarted.promise;
    await card.getByText("Rerun accepted. Waiting for the new job to appear in Jobs.").waitFor();
    assert.equal(await resume.count(), 0);
    assert.equal(await card.getByRole("button", { name: "Choose another output folder" }).isDisabled(), true);
    assert.equal(attempts, 2);

    releaseListing.resolve();
    await page
      .getByRole("region", { name: "Queued", exact: true })
      .getByText("Realign genome", { exact: true })
      .waitFor();
    const history = page.getByRole("region", { name: "History" });
    await history.getByText("Recovery options").click();
    await history.getByRole("button", { name: "Resume", exact: true }).waitFor();
  }
);

test("An uncertain rerun can be unlocked only after a fresh Jobs snapshot", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  await page.clock.install();
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const original = {
    id: "interrupted",
    op: "reads/realign",
    status: "interrupted",
    created: "2026-01-01",
    supports_step_resume: true,
    output_count: 0,
  };
  let jobs = [original];
  let hold = "";
  let attempts = 0;
  const oldStarted = Promise.withResolvers();
  const freshStarted = Promise.withResolvers();
  const releaseOld = Promise.withResolvers();
  const releaseFresh = Promise.withResolvers();
  t.after(() => {
    releaseOld.resolve();
    releaseFresh.resolve();
  });
  await page.route("**/api/next/jobs/interrupted?connect=1", (route) => route.fulfill({ json: original }));
  await page.route("**/api/next/jobs?*", async (route) => {
    const snapshot = jobs;
    if (hold === "old") {
      hold = "fresh";
      oldStarted.resolve();
      await releaseOld.promise;
    } else if (hold === "fresh") {
      hold = "";
      freshStarted.resolve();
      await releaseFresh.promise;
    }
    return route.fulfill({ json: { jobs: snapshot } });
  });
  await page.route("**/v1/jobs/interrupted/rerun", (route) => {
    attempts++;
    if (attempts === 1) return route.abort();
    const child = { ...original, id: "replacement", status: "queued", rerun_of: original.id };
    jobs = [original, child];
    return route.fulfill({ status: 202, json: child });
  });
  await page.goto(`${url}/next/jobs`);
  const card = page.getByRole("region", { name: "Needs you" });
  const resume = card.getByRole("button", { name: "Resume", exact: true });
  const alternate = card.getByRole("button", { name: "Choose another output folder" });
  const allow = card.getByRole("button", { name: "No new job appeared — allow retry" });
  await resume.waitFor();
  hold = "old";
  await page.clock.fastForward(5000);
  await oldStarted.promise;
  await resume.click();
  await card.getByText("Waiting for a fresh job list before enabling retry.").waitFor();
  assert.equal(await alternate.isDisabled(), true);
  releaseOld.resolve();
  await freshStarted.promise;
  assert.equal(await allow.count(), 0, "A request begun before the failed rerun cannot unlock it");
  assert.equal(await resume.count(), 0);

  releaseFresh.resolve();
  await allow.waitFor();
  assert.equal(await resume.count(), 0, "A fresh snapshot does not automatically unlock rerun");
  await card.getByRole("link", { name: "View job", exact: true }).click();
  const resultRerun = page.getByRole("button", { name: "Run again", exact: true });
  await resultRerun.waitFor();
  assert.equal(await resultRerun.isDisabled(), true);
  await page.getByRole("button", { name: "No new job appeared — allow retry" }).click();
  assert.equal(await resultRerun.isEnabled(), true);
  await page.getByRole("banner").getByRole("link", { name: "Jobs", exact: true }).click();
  await resume.waitFor();
  assert.equal(await alternate.isEnabled(), true);
  assert.equal(attempts, 1, "Unlocking retry must not send another job");
  await resume.click();
  await page.getByText("Queued the new job.").waitFor();
  assert.equal(attempts, 2);
});

test(
  "Jobs history cancellation restores focus when disconnect disables the connected opener",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t, { installClock: true });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const jobs = [
      {
        id: "disconnected-synthetic-job",
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-06T02:00:00Z",
        finished: "2026-12-06T02:10:00Z",
        output_count: 1,
      },
    ];
    let disconnected = false;
    const removalRequests = [];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
    await page.route(listUrl, (route) =>
      disconnected
        ? route.fulfill({ status: 503, json: { error: { code: "job_server_unavailable" } } })
        : route.fulfill({ json: { jobs, complete: true } })
    );
    await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
    await page.route("**/v1/job-history/**", (route) => {
      removalRequests.push(route.request().url());
      return route.fulfill({ json: { removed: [] } });
    });
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const history = page.getByRole("region", { name: "History" });
    const row = history.locator('[data-job-id="disconnected-synthetic-job"]');
    const opener = row.locator(".history-remove");
    const heading = history.getByRole("heading", { name: "History", exact: true });
    await row.getByRole("checkbox").check();
    await opener.click();
    const originalOpener = await opener.elementHandle();
    assert.ok(originalOpener);
    t.after(() => originalOpener.dispose());
    const dialog = page.getByRole("dialog");
    const keep = dialog.getByRole("button", { name: "Keep history" });
    await keep.waitFor();

    // Unlike removal in another window, a disconnect keeps the same DOM button but disables it.
    disconnected = true;
    const failedRefresh = page.waitForResponse(listUrl);
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.clock.runFor(100);
    assert.equal((await failedRefresh).status(), 503);
    await row.locator(".history-remove:disabled").waitFor({ state: "attached" });
    assert.equal(await originalOpener.evaluate((el) => el.isConnected && el.disabled), true);
    assert.equal(await dialog.getByRole("button", { name: "Remove from history", exact: true }).isDisabled(), true);
    assert.equal(
      await keep.evaluate((el) => el === document.activeElement),
      true,
      "disconnect must not steal dialog focus"
    );

    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(
      await heading.evaluate((el) => el === document.activeElement),
      true,
      "a connected disabled opener needs the History fallback"
    );
    assert.equal(await heading.getAttribute("tabindex"), "-1", "the fallback is not an extra tab stop");
    assert.equal(await originalOpener.evaluate((el) => el.isConnected && el.disabled), true);
    assert.equal(await row.getByRole("checkbox").isChecked(), true, "cancellation retains selection");
    assert.deepEqual(removalRequests, [], "disconnected cancellation never removes history");
  }
);

for (const dismiss of ["Keep history", "Escape"]) {
  test(
    `Jobs history cancellation restores focus when another window removes the opener (${dismiss})`,
    { timeout: 60_000 },
    async (t) => {
      const { page, url } = await openBrowser(t, { installClock: true });
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      });
      let jobs = ["removed-elsewhere", "remaining"].map((id, index) => ({
        id,
        op: "qc/coverage",
        status: "succeeded",
        created: `2026-12-06T0${2 - index}:00:00Z`,
        finished: `2026-12-06T0${2 - index}:10:00Z`,
        output_count: 1,
      }));
      const removalRequests = [];
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
      );
      await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
      const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
      await page.route(listUrl, (route) => route.fulfill({ json: { jobs, complete: true } }));
      await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
      await page.route("**/v1/job-history/**", (route) => {
        removalRequests.push(route.request().url());
        return route.fulfill({ json: { removed: [] } });
      });
      await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
      const history = page.getByRole("region", { name: "History" });
      const removedRow = history.locator('[data-job-id="removed-elsewhere"]');
      const remainingRow = history.locator('[data-job-id="remaining"]');
      const opener = removedRow.locator(".history-remove");
      const dialog = page.getByRole("dialog");
      const keep = dialog.getByRole("button", { name: "Keep history" });
      const cancel = () => (dismiss === "Escape" ? page.keyboard.press("Escape") : keep.click());
      const heading = history.getByRole("heading", { name: "History", exact: true });
      const jobsHeading = page.getByRole("heading", { name: "Jobs", level: 1, exact: true });
      await remainingRow.getByRole("checkbox").check();

      // Normal cancellation must still return to the original button and retain selection.
      await opener.click();
      await keep.waitFor();
      await cancel();
      assert.equal(await opener.evaluate((el) => el === document.activeElement), true);
      assert.equal(await remainingRow.getByRole("checkbox").isChecked(), true);

      await opener.click();
      jobs = jobs.filter((job) => job.id !== "removed-elsewhere");
      const refreshed = page.waitForResponse(listUrl);
      await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
      await page.clock.runFor(100);
      await refreshed;
      await removedRow.waitFor({ state: "detached" });
      assert.equal(
        await keep.evaluate((el) => el === document.activeElement),
        true,
        "refresh must not steal dialog focus"
      );
      await cancel();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(
        await heading.evaluate((el) => el === document.activeElement),
        true,
        "Cancel needs a stable fallback"
      );
      assert.equal(await remainingRow.getByRole("checkbox").isChecked(), true);

      // The last row's removal also removes the History section; Jobs remains stable.
      await remainingRow.locator(".history-remove").click();
      jobs = [];
      const emptied = page.waitForResponse(listUrl);
      await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
      await page.clock.runFor(100);
      await emptied;
      await remainingRow.waitFor({ state: "detached" });
      await cancel();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(await jobsHeading.evaluate((el) => el === document.activeElement), true);
      assert.equal(await jobsHeading.getAttribute("tabindex"), "-1", "the fallback is not an extra tab stop");
      assert.deepEqual(removalRequests, [], "cancellation never removes history");

      // Route navigation owns focus after the Jobs component is unmounted.
      await page.getByRole("link", { name: "Library", exact: true }).click();
      await page.getByRole("heading", { name: "Library", level: 1, exact: true }).waitFor();
      await jobsHeading.waitFor({ state: "detached" });
      const main = page.locator("#main-content");
      await main.focus();
      await page.clock.runFor(100);
      assert.equal(await main.evaluate((el) => el === document.activeElement), true);
    }
  );
}

for (const navigateBeforeCompletion of [false, true]) {
  test(
    `Jobs history removal restores only its own page focus (navigate=${navigateBeforeCompletion})`,
    { timeout: 60_000 },
    async (t) => {
      const { page, url } = await openBrowser(t);
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
      });
      const job = {
        id: "only-synthetic-job",
        op: "qc/coverage",
        status: "succeeded",
        created: "2026-12-06T02:00:00Z",
        finished: "2026-12-06T02:10:00Z",
        output_count: 1,
      };
      const retainedJob = { ...job, id: "retained-synthetic-job" };
      let jobs = navigateBeforeCompletion ? [job, retainedJob] : [job];
      let releaseRemoval;
      const removalHeld = new Promise((resolve) => {
        releaseRemoval = resolve;
      });
      t.after(() => releaseRemoval());
      const removalRecorded = Promise.withResolvers();
      const removalRequests = [];
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
      );
      await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
      const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
      await page.route(listUrl, (route) => route.fulfill({ json: { jobs, complete: true } }));
      await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
      await page.route("**/v1/job-history/**", async (route) => {
        const request = route.request();
        assert.equal(request.headers()["x-gfc-token"], "fixture-shell-credential");
        removalRequests.push({ method: request.method(), path: new URL(request.url()).pathname });
        removalRecorded.resolve();
        await removalHeld;
        jobs = jobs.filter((listed) => listed.id !== job.id);
        await route.fulfill({ json: { removed: [job.id] } });
      });
      await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
      const history = page.getByRole("region", { name: "History" });
      const row = history.locator(`[data-job-id="${job.id}"]`);
      const jobsHeading = page.getByRole("heading", { name: "Jobs", level: 1, exact: true });
      const main = page.locator("#main-content");
      await row.waitFor();
      await main.focus();
      await pressTab(page);
      assert.equal(
        await history.getByRole("checkbox", { name: "Select all" }).evaluate((el) => el === document.activeElement),
        true,
        "the Jobs heading must not add a normal Tab stop"
      );
      await row.locator(".history-remove").click();
      const sent = page.waitForRequest("**/v1/job-history/**");
      await page.getByRole("dialog").getByRole("button", { name: "Remove from history", exact: true }).click();
      await sent;
      // The request event can arrive before the route mock records it; keep the response held.
      await removalRecorded.promise;
      assert.deepEqual(removalRequests, [{ method: "DELETE", path: "/v1/job-history/only-synthetic-job" }]);

      if (navigateBeforeCompletion) {
        await page.getByRole("link", { name: "Library", exact: true }).click();
        await page.getByRole("heading", { name: "Library", level: 1, exact: true }).waitFor();
        await jobsHeading.waitFor({ state: "detached" });
        // Return to a new Jobs instance: the old request must not focus its heading either.
        await page.getByRole("link", { name: "Jobs", exact: true }).click();
        await row.waitFor();
        await history.locator(`[data-job-id="${retainedJob.id}"]`).waitFor();
        await main.focus();
        assert.equal(await main.evaluate((el) => el === document.activeElement), true);
      }
      const removed = page.waitForResponse("**/v1/job-history/**");
      releaseRemoval();
      await (await removed).finished();
      await row.waitFor({ state: "detached" });
      if (navigateBeforeCompletion) {
        await history.locator(`[data-job-id="${retainedJob.id}"]`).waitFor();
        await history.getByRole("heading", { name: "History", exact: true }).waitFor();
        assert.equal(
          await main.evaluate((el) => el === document.activeElement),
          true,
          "old completion must not steal focus"
        );
      } else {
        await page.getByText("Removed 1 entry from history. Saved output files were kept.").waitFor();
        assert.equal(
          await jobsHeading.evaluate((el) => el === document.activeElement),
          true,
          "last removal needs the Jobs fallback"
        );
        await pressTab(page);
        assert.equal(
          await page
            .getByRole("button", { name: "Dismiss", exact: true })
            .evaluate((el) => el === document.activeElement),
          true,
          "Tab continues to the removal notice action"
        );
      }
      assert.deepEqual(removalRequests, [{ method: "DELETE", path: "/v1/job-history/only-synthetic-job" }]);
    }
  );
}

test(
  "Jobs selected history removal keeps hidden selections and the dialog snapshot",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t, { installClock: true });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const finishedJob = (index) => ({
      id: `h${index}`,
      op: "qc/coverage",
      status: "succeeded",
      created: `2026-12-06T0${8 - index}:00:00Z`,
      finished: `2026-12-06T0${8 - index}:10:00Z`,
      output_count: 1,
    });
    let jobs = Array.from({ length: 7 }, (_, index) => finishedJob(index + 1));
    const requests = [];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
    await page.route(listUrl, (route) => route.fulfill({ json: { jobs, complete: true } }));
    await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
    await page.route("**/v1/job-history/**", (route) => {
      const request = route.request();
      assert.equal(request.headers()["x-gfc-token"], "fixture-shell-credential");
      const ids = request.postDataJSON()?.ids ?? [];
      requests.push({ method: request.method(), ids });
      const removed = jobs.filter((job) => ids.includes(job.id)).map((job) => job.id);
      jobs = jobs.filter((job) => !removed.includes(job.id));
      return route.fulfill({ json: { removed } });
    });
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const history = page.getByRole("region", { name: "History", exact: true });
    const more = history.getByRole("button", { name: /^Show \d+ older jobs?$/ });
    const h7 = history.locator('[data-job-id="h7"]');
    const h5 = history.locator('[data-job-id="h5"]');
    const h0 = history.locator('[data-job-id="h0"]');
    await more.click();
    await h7.getByRole("checkbox").check();
    await history.getByRole("button", { name: "Show fewer jobs" }).click();
    await h7.waitFor({ state: "detached" });
    await h5.getByRole("checkbox").check();
    const selected = history.getByRole("button", { name: "Remove selected (1)", exact: true });
    await selected.click();
    const dialog = page.getByRole("dialog");
    const keep = dialog.getByRole("button", { name: "Keep history", exact: true });
    await keep.waitFor();

    jobs = [finishedJob(0), ...jobs];
    const refreshed = page.waitForResponse(listUrl);
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.clock.runFor(100);
    await refreshed;
    await h0.waitFor();
    await h5.waitFor({ state: "detached" });
    assert.equal(await keep.evaluate((el) => el === document.activeElement), true);
    await dialog.getByRole("button", { name: "Remove from history", exact: true }).click();
    await dialog.waitFor({ state: "hidden" });
    const heading = history.getByRole("heading", { name: "History", exact: true });
    await page.waitForFunction((element) => element === document.activeElement, await heading.elementHandle());
    assert.deepEqual(
      requests,
      [{ method: "POST", ids: ["h5"] }],
      "confirm must use only visible IDs captured when opening"
    );

    await more.click();
    await h7.waitFor();
    assert.equal(await h7.getByRole("checkbox").isChecked(), true, "hidden selection remains remembered");
    assert.equal(await h0.getByRole("checkbox").isChecked(), false, "new history was never selected");
    assert.equal(await h5.count(), 0);
    assert.deepEqual(jobs.map((job) => job.id).sort(), ["h0", "h1", "h2", "h3", "h4", "h6", "h7"]);

    await history.getByRole("button", { name: "Show fewer jobs" }).click();
    await h7.waitFor({ state: "detached" });
    assert.equal(await history.locator("[data-job-id]").count(), 5);
    await history.getByRole("button", { name: "Clear finished history", exact: true }).click();
    const cleared = page.waitForResponse("**/v1/job-history/remove");
    await dialog.getByRole("button", { name: "Clear finished history", exact: true }).click();
    await cleared;
    await dialog.waitFor({ state: "hidden" });
    assert.deepEqual(
      requests.at(-1),
      { method: "POST", ids: ["h0", "h1", "h2", "h3", "h4", "h6", "h7"] },
      "collapsed Clear must remove every remaining history ID, not just the preview"
    );
    assert.deepEqual(jobs, []);
  }
);

async function checkHistoryConfirmation(t, mode) {
  const { page, url } = await openBrowser(t, { installClock: true });
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
  });
  const failed = {
    id: "original-failure",
    op: "reads/sort",
    status: "failed",
    created: "2026-12-06T00:00:00Z",
    finished: "2026-12-06T00:10:00Z",
    output_count: 0,
    error: { message: "Synthetic sort failure" },
  };
  const retry = {
    id: "successful-retry",
    op: failed.op,
    status: "succeeded",
    created: "2026-12-06T02:00:00Z",
    finished: "2026-12-06T02:10:00Z",
    output_count: 1,
    rerun_of: failed.id,
  };
  const stable = { ...retry, id: "captured-history", rerun_of: undefined };
  const newlyFinished = { ...stable, id: "new-history", finished: "2026-12-06T03:00:00Z" };
  const hasStable = mode !== "clear-empty";
  let jobs = [failed, retry, ...(hasStable ? [stable] : [])];
  const requests = [];
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
  );
  await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
  const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
  await page.route(listUrl, (route) => route.fulfill({ json: { jobs, complete: true } }));
  await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
  await page.route("**/v1/job-history/**", (route) => {
    const request = route.request();
    assert.equal(request.headers()["x-gfc-token"], "fixture-shell-credential");
    const ids =
      request.method() === "POST" ? request.postDataJSON().ids : [new URL(request.url()).pathname.split("/").at(-1)];
    requests.push({ method: request.method(), ids });
    const removed = jobs.filter((job) => ids.includes(job.id)).map((job) => job.id);
    jobs = jobs.filter((job) => !removed.includes(job.id));
    return route.fulfill({ json: { removed } });
  });
  await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
  const history = page.getByRole("region", { name: "History", exact: true });
  const attention = page.getByRole("region", { name: "Needs you", exact: true });
  const failedRow = history.locator(`[data-job-id="${failed.id}"]`);
  const stableRow = history.locator(`[data-job-id="${stable.id}"]`);
  const clear = history.getByRole("button", { name: "Clear finished history", exact: true });
  const heading = history.getByRole("heading", { name: "History", exact: true });
  await failedRow.waitFor();
  assert.equal(await attention.getByRole("article").count(), 0, "successful retry initially resolves the failure");
  if (mode === "selected") {
    await failedRow.getByRole("checkbox").check();
    await history.getByRole("button", { name: "Remove selected (1)", exact: true }).click();
  } else if (mode === "single") {
    await failedRow.locator(".history-remove").click();
  } else {
    if (hasStable) await stableRow.getByRole("checkbox").check();
    await clear.click();
  }
  const dialog = page.getByRole("dialog");
  const keep = dialog.getByRole("button", { name: "Keep history", exact: true });
  await keep.waitFor();

  // Another window removes the successful retry; a different job finishes meanwhile.
  jobs = [failed, ...(hasStable ? [stable] : []), newlyFinished];
  const refreshed = page.waitForResponse(listUrl);
  await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
  await page.clock.runFor(100);
  await refreshed;
  await failedRow.waitFor({ state: "detached" });
  await attention.getByRole("article").waitFor();
  await history.locator(`[data-job-id="${newlyFinished.id}"]`).waitFor();
  assert.equal(
    await keep.evaluate((el) => el === document.activeElement),
    true,
    "snapshot must not steal dialog focus"
  );

  if (mode === "cancel") {
    await keep.click();
  } else {
    const confirm = dialog.getByRole("button", {
      name: mode.startsWith("clear") ? "Clear finished history" : "Remove from history",
      exact: true,
    });
    await confirm.click();
  }
  await dialog.waitFor({ state: "hidden" });
  // Closing the dialog can focus Clear before removal settles; wait until it is enabled too.
  const focusTarget = mode === "selected" || mode === "single" ? heading : clear;
  await page.waitForFunction(
    (element) => element === document.activeElement && !element.matches(":disabled"),
    await focusTarget.elementHandle()
  );
  const expected =
    mode === "clear"
      ? [{ method: "POST", ids: [stable.id] }]
      : mode === "selected"
        ? [{ method: "POST", ids: [failed.id] }]
        : mode === "single"
          ? [{ method: "DELETE", ids: [failed.id] }]
          : [];
  assert.deepEqual(requests, expected, "Clear must send only captured IDs still in History, never an empty list");
  const explicit = mode === "selected" || mode === "single";
  assert.equal(await attention.getByRole("article").count(), explicit ? 0 : 1);
  assert.equal(
    jobs.some((job) => job.id === failed.id),
    !explicit
  );
  assert.equal(
    await history.locator(`[data-job-id="${newlyFinished.id}"]`).count(),
    1,
    "new history is not captured retroactively"
  );
  assert.equal(await stableRow.count(), hasStable && mode !== "clear" ? 1 : 0);
  if (mode === "cancel") assert.equal(await stableRow.getByRole("checkbox").isChecked(), true);
}

test("Jobs history confirmation rechecks only Clear IDs (clear)", { timeout: 60_000 }, (t) =>
  checkHistoryConfirmation(t, "clear")
);

test("Jobs history confirmation rechecks only Clear IDs (clear-empty)", { timeout: 60_000 }, (t) =>
  checkHistoryConfirmation(t, "clear-empty")
);

test("Jobs history confirmation rechecks only Clear IDs (selected)", { timeout: 60_000 }, (t) =>
  checkHistoryConfirmation(t, "selected")
);

test("Jobs history confirmation rechecks only Clear IDs (single)", { timeout: 60_000 }, (t) =>
  checkHistoryConfirmation(t, "single")
);

test("Jobs history confirmation rechecks only Clear IDs (cancel)", { timeout: 60_000 }, (t) =>
  checkHistoryConfirmation(t, "cancel")
);

test(
  "#2785: Jobs history expands in bounded batches without losing selection or focus",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    const jobs = Array.from({ length: 112 }, (_, i) => ({
      id: `paged-${i}`,
      op: "reads/index",
      status: "succeeded",
      created: new Date(Date.UTC(2026, 11, 6, 0, i)).toISOString(),
      finished: new Date(Date.UTC(2026, 11, 6, 0, i, 30)).toISOString(),
      output_count: 1,
    }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const history = page.getByRole("region", { name: "History", exact: true });
    const more = history.getByRole("button", { name: /^Show \d+ older jobs?$/ });
    const fewer = history.getByRole("button", { name: "Show fewer jobs" });
    const rows = history.getByRole("listitem");
    await more.waitFor();
    assert.equal(await rows.count(), 5);
    const showing = history.getByRole("status");
    assert.deepEqual(await showing.allTextContents(), ["Showing 5 of 112"]);
    await history.getByRole("checkbox", { name: "Select all", exact: true }).check();
    await more.click();
    await fewer.waitFor();
    assert.equal(await rows.count(), 55);
    assert.deepEqual(await showing.allTextContents(), ["Showing 55 of 112"]);
    await history.getByRole("button", { name: "Remove selected (5)" }).waitFor();
    assert.equal(await more.evaluate((el) => el === document.activeElement), true);
    await more.click();
    assert.equal(await rows.count(), 105);
    assert.deepEqual(await showing.allTextContents(), ["Showing 105 of 112"]);
    assert.equal(await more.textContent().then((text) => text.trim()), "Show 7 older jobs");
    await more.click();
    assert.equal(await rows.count(), 112);
    assert.deepEqual(await showing.allTextContents(), ["Showing 112 of 112"]);
    assert.equal(await more.count(), 0);
    assert.equal(await fewer.getAttribute("aria-expanded"), null);
    assert.equal(await fewer.evaluate((el) => el === document.activeElement), true);
    assert.deepEqual(
      await rows.evaluateAll((elements) => elements.map((el) => el.getAttribute("data-job-id"))),
      jobs.toReversed().map((job) => job.id)
    );
    // Clear still covers the whole finished history, not just the displayed batch.
    await fewer.click();
    assert.equal(await rows.count(), 5);
    assert.deepEqual(await showing.allTextContents(), ["Showing 5 of 112"]);
    assert.equal(await more.evaluate((el) => el === document.activeElement), true);
    await history.getByRole("button", { name: "Remove selected (5)" }).waitFor();
    await history.getByRole("button", { name: "Clear finished history" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("heading", { name: "Clear 112 finished jobs from history?" }).waitFor(); // locator-guard: dynamic — fixture-derived count
    await dialog.getByRole("button", { name: "Keep history" }).click();
    await more.click();
    assert.equal(await rows.count(), 55);
  }
);

test(
  "#2785: Jobs fully expanded history keeps the oldest selection and focus when a job finishes",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t, { installClock: true });
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    // Exactly one full batch beyond the preview exercises the final-batch boundary.
    let jobs = Array.from({ length: 55 }, (_, i) => ({
      id: `arriving-${i}`,
      op: "reads/index",
      status: "succeeded",
      created: new Date(Date.UTC(2026, 11, 6, 0, i)).toISOString(),
      finished: new Date(Date.UTC(2026, 11, 6, 0, i, 30)).toISOString(),
      output_count: 1,
    }));
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    const listUrl = /\/api\/next\/jobs\?detail=1(?:&connect=1)?$/;
    await page.route(listUrl, (route) => route.fulfill({ json: { jobs, complete: true } }));
    await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const history = page.getByRole("region", { name: "History", exact: true });
    const more = history.getByRole("button", { name: /^Show \d+ older jobs?$/ });
    await more.click();
    const oldest = history.locator('[data-job-id="arriving-0"]');
    const selected = oldest.getByRole("checkbox");
    await selected.check();
    await selected.focus();
    await history.getByRole("button", { name: "Remove selected (1)" }).waitFor();
    jobs = [...jobs, { ...jobs.at(-1), id: "newly-finished", finished: "2026-12-06T01:00:00Z" }];
    const refreshed = page.waitForResponse(listUrl);
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.clock.runFor(100);
    await refreshed;
    await history.locator('[data-job-id="newly-finished"]').waitFor();
    assert.equal(await oldest.count(), 1, "the oldest row stays mounted after new history arrives");
    assert.equal(await history.getByRole("listitem").count(), 56);
    assert.equal(await more.count(), 0);
    assert.equal(await selected.isChecked(), true);
    assert.equal(await selected.evaluate((el) => el === document.activeElement), true);
    await history.getByRole("button", { name: "Remove selected (1)" }).waitFor();
    await history.getByRole("button", { name: "Show fewer jobs" }).click();
    assert.equal(await history.getByRole("listitem").count(), 5);
    assert.equal(await oldest.count(), 0);
    await more.click();
    assert.equal(await history.getByRole("listitem").count(), 55);
    assert.equal(await oldest.count(), 0, "collapsing resets show-all to bounded batches");
    await more.click();
    assert.equal(await selected.isChecked(), true);
  }
);

test(
  "#2203: local desktop removes single and bulk job history with output-preservation confirmation and hides controls remotely",
  { timeout: 60_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell-credential";
    });
    let remote = false;
    const cancelRequests = [];
    const historyRequests = [];
    let jobs = [
      { id: "active-run", op: "reads/realign", status: "running", created: "2026-12-06T06:00:00Z", output_count: 0 },
      {
        id: "needs-you",
        op: "reads/sort",
        status: "failed",
        created: "2026-12-06T05:00:00Z",
        finished: "2026-12-06T05:01:00Z",
        output_count: 0,
        error: { message: "Disk full" },
      },
      ...Array.from({ length: 6 }, (_, i) => ({
        id: `done-${i + 1}`,
        op: i % 2 === 0 ? "reads/index" : "qc/coverage",
        status: i === 2 ? "cancelled" : "succeeded",
        created: `2026-12-06T0${i}:00:00Z`,
        finished: `2026-12-06T0${i}:10:00Z`,
        output_count: 1,
        inputs: { paths: [`/fixtures/sample-${i + 1}.bam`] },
      })),
    ];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote, network: { mode: "off", consent: "deferred" } } })
    );
    await page.route("**/v1/library*", (route) => route.fulfill({ json: { people: [], unassigned: [] } }));
    await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) => route.fulfill({ json: { jobs } }));
    await page.route("**/api/next/jobs/active-run/events", (route) => route.fulfill({ status: 503 }));
    await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) => {
      if (route.request().method() === "DELETE") cancelRequests.push(route.request().url());
      return route.fulfill({ status: 409, json: { error: { code: "finished" } } });
    });
    await page.route(/\/v1\/job-history\/[A-Za-z0-9-]+$/, (route) => {
      const request = route.request();
      assert.equal(request.headers()["x-gfc-token"], "fixture-shell-credential");
      if (request.method() === "DELETE") {
        const id = request.url().split("/").at(-1);
        historyRequests.push({ method: "DELETE", id });
        const removed = jobs.some((job) => job.id === id) ? [id] : [];
        jobs = jobs.filter((job) => job.id !== id);
        return route.fulfill({ json: { removed } });
      }
      return route.fulfill({ status: 405, json: {} });
    });
    await page.route("**/v1/job-history/remove", (route) => {
      const request = route.request();
      assert.equal(request.headers()["x-gfc-token"], "fixture-shell-credential");
      const { ids } = request.postDataJSON();
      historyRequests.push({ method: "POST", ids });
      const existing = new Set(jobs.map((job) => job.id));
      const removed = ids.filter((id) => existing.has(id));
      const removedSet = new Set(removed);
      jobs = jobs.filter((job) => !removedSet.has(job.id));
      return route.fulfill({ json: { removed } });
    });

    await page.goto(`${url}/next/jobs`, { waitUntil: "domcontentloaded" });
    const history = page.getByRole("region", { name: "History" });
    await history.getByRole("button", { name: "Clear finished history" }).waitFor();
    await assertMainFits(page);

    // Per-row remove: cancelling keeps the entry; confirming removes it while keeping outputs.
    const firstRow = history.getByRole("listitem").first();
    await firstRow.getByText("sample-6.bam", { exact: true }).waitFor(); // locator-guard: dynamic — fixture filename
    await firstRow.getByRole("button", { name: /Remove .* from history/ }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByText(/Saved output files on disk are kept/).waitFor();
    assert.equal(
      await dialog.getByRole("button", { name: "Keep history" }).evaluate((el) => el === document.activeElement),
      true
    );
    await dialog.getByRole("button", { name: "Keep history" }).click();
    assert.equal(await dialog.count(), 0);
    assert.equal(await history.getByText("sample-6.bam", { exact: true }).count(), 1); // locator-guard: dynamic — fixture filename
    assert.deepEqual(historyRequests, []);

    await firstRow.getByRole("button", { name: /Remove .* from history/ }).click();
    await dialog.getByRole("button", { name: "Remove from history" }).click();
    await page.getByText("Removed 1 entry from history. Saved output files were kept.").waitFor();
    assert.equal(await history.getByText("sample-6.bam", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename
    await page.reload({ waitUntil: "domcontentloaded" });
    await history.getByRole("button", { name: "Clear finished history" }).waitFor();
    assert.equal(await history.getByText("sample-6.bam", { exact: true }).count(), 0); // locator-guard: dynamic — fixture filename

    // Select all toggles all visible rows; partial selection marks it indeterminate.
    const selectAll = history.getByRole("checkbox", { name: "Select all" });
    await selectAll.check();
    await history.getByRole("button", { name: "Remove selected (5)" }).waitFor();
    await selectAll.uncheck();
    assert.equal(await history.getByRole("button", { name: /Remove selected/ }).count(), 0);

    // Bulk checkbox selection + Remove selected.
    const rows = history.getByRole("listitem");
    await rows.nth(0).getByRole("checkbox").check();
    await rows.nth(1).getByRole("checkbox").check();
    assert.equal(await selectAll.evaluate((el) => Boolean(el.indeterminate)), true);
    await history.getByRole("button", { name: "Remove selected (2)" }).click();
    await dialog.getByRole("heading", { name: "Remove 2 selected jobs from history?" }).waitFor();
    await dialog.getByText(/Saved output files on disk are kept/).waitFor();
    await dialog.getByRole("button", { name: "Remove from history" }).click();
    await page.getByText("Removed 2 entries from history. Saved output files were kept.").waitFor();
    assert.equal(await history.getByRole("listitem").count(), 3);
    await page.reload({ waitUntil: "domcontentloaded" });
    await history.getByRole("button", { name: "Clear finished history" }).waitFor();
    assert.equal(await history.getByRole("listitem").count(), 3);

    // Narrow viewport check before clearing remaining history.
    await page.setViewportSize({ width: 390, height: 844 });
    await assertMainFits(page);
    await page.setViewportSize({ width: 1440, height: 900 });

    // Clear finished history keeps active and Needs you jobs intact.
    await history.getByRole("button", { name: "Clear finished history" }).click();
    await dialog.getByRole("heading", { name: "Clear 3 finished jobs from history?" }).waitFor();
    await dialog
      .getByText(/Running, queued, and Needs you jobs stay, and saved output files on disk are kept/)
      .waitFor();
    await dialog.getByRole("button", { name: "Clear finished history" }).click();
    await page.getByText("Removed 3 entries from history. Saved output files were kept.").waitFor();
    await history.getByText("No finished jobs.").waitFor();
    await page.getByRole("region", { name: "Running", exact: true }).getByRole("article").waitFor();
    await page.getByRole("region", { name: "Needs you" }).getByRole("article").waitFor();
    await page.reload({ waitUntil: "domcontentloaded" });
    await history.getByText("No finished jobs.").waitFor();
    assert.deepEqual(cancelRequests, []);
    assert.deepEqual(historyRequests, [
      { method: "DELETE", id: "done-6" },
      { method: "POST", ids: ["done-5", "done-4"] },
      { method: "POST", ids: ["done-3", "done-2", "done-1"] },
    ]);

    // Remote browser must not expose history-removal controls and must lock running and queued cancel actions.
    remote = true;
    jobs = [
      { id: "active-run", op: "reads/realign", status: "running", created: "2026-12-06T06:00:00Z", output_count: 0 },
      { id: "remote-queued", op: "reads/sort", status: "queued", created: "2026-12-06T06:01:00Z", output_count: 0 },
      {
        id: "remote-queued-dl",
        op: "ref/get",
        lane: "download",
        status: "queued",
        created: "2026-12-06T06:02:00Z",
        output_count: 0,
        queue: { position: 2, eta_s: 30, reason: "download_slot" },
      },
      {
        id: "remote-done",
        op: "reads/index",
        status: "succeeded",
        created: "2026-12-06T01:00:00Z",
        finished: "2026-12-06T01:05:00Z",
        output_count: 1,
      },
    ];
    await page.reload({ waitUntil: "domcontentloaded" });
    await history.getByRole("listitem").waitFor();
    assert.equal(await history.getByRole("button", { name: "Clear finished history" }).count(), 0);
    assert.equal(await history.getByRole("button", { name: /Remove .* from history/ }).count(), 0);
    assert.equal(await history.getByRole("checkbox").count(), 0);
    const runningStop = page
      .getByRole("region", { name: "Running", exact: true })
      .getByRole("button", { name: "Stop job…" });
    await runningStop.waitFor();
    assert.equal(await runningStop.isDisabled(), true);
    const queuedCancel = page
      .getByRole("region", { name: "Queued", exact: true })
      .getByRole("button", { name: "Cancel" });
    await queuedCancel.waitFor();
    assert.equal(await queuedCancel.isDisabled(), true);
    const queuedDownloadRemove = page
      .getByRole("region", { name: "Downloads", exact: true })
      .getByRole("button", { name: "Remove" });
    await queuedDownloadRemove.waitFor();
    assert.equal(await queuedDownloadRemove.isDisabled(), true);
    assert.deepEqual(cancelRequests, []);
  }
);

test(
  "#2195: Start over is hidden for destructive jobs in both JobCard and JobResult",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    const failedUnindex = {
      id: "failed-unindex",
      op: "reads/unindex",
      kind: "job",
      status: "failed",
      destructive: true,
      created: "2026-12-06T01:00:00Z",
      finished: "2026-12-06T01:01:00Z",
      error: { message: "Could not remove index" },
    };
    const failedRefDelete = {
      id: "failed-ref-delete",
      op: "data/get",
      kind: "job",
      status: "failed",
      destructive: true,
      created: "2026-12-06T01:02:00Z",
      finished: "2026-12-06T01:03:00Z",
      error: { message: "Could not remove gene map" },
    };
    const failedIndex = {
      id: "failed-index",
      op: "reads/index",
      kind: "job",
      status: "failed",
      created: "2026-12-06T01:04:00Z",
      finished: "2026-12-06T01:05:00Z",
      error: { message: "Indexing failed" },
    };
    const finishedUnset = {
      id: "done-unset",
      op: "library/facts/unset",
      kind: "job",
      status: "succeeded",
      destructive: true,
      created: "2026-12-06T01:06:00Z",
      finished: "2026-12-06T01:07:00Z",
      result: { metrics: {} },
    };
    const allJobs = [failedUnindex, failedRefDelete, failedIndex, finishedUnset];
    const byId = new Map(allJobs.map((job) => [job.id, job]));

    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" } } })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people: [], unassigned: [] } })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: allJobs } }));
    await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = new URL(route.request().url()).pathname.split("/").at(-1);
      const job = byId.get(id);
      return job ? route.fulfill({ json: job }) : route.fulfill({ status: 404, json: { error: "missing" } });
    });
    await page.route("**/api/next/jobs/*/log", (route) => route.fulfill({ body: "" }));
    await page.route("**/api/next/jobs/*/outputs", (route) => route.fulfill({ json: { files: [] } }));
    await page.route("**/api/next/jobs/*/provenance", (route) => route.fulfill({ json: { version: "1.0" } }));

    await page.goto(`${url}/next/jobs`);
    const attention = page.getByRole("region", { name: "Needs you" });
    await attention.waitFor();
    const unindexCard = attention.locator("article.job-card").filter({ hasText: "Could not remove index" });
    await unindexCard.waitFor();
    assert.equal(await unindexCard.getByRole("button", { name: "Run again", exact: true }).count(), 0);

    const refDeleteCard = attention.locator("article.job-card").filter({ hasText: "Could not remove gene map" });
    await refDeleteCard.waitFor();
    assert.equal(await refDeleteCard.getByRole("button", { name: "Run again", exact: true }).count(), 0);

    const indexCard = attention.locator("article.job-card").filter({ hasText: "Indexing failed" });
    await indexCard.waitFor();
    assert.equal(await indexCard.getByRole("button", { name: "Run again", exact: true }).count(), 1);

    // JobResult also hides "Run again" for destructive jobs while keeping it for non-destructive jobs.
    await page.goto(`${url}/next/jobs/done-unset`);
    await page.getByRole("link", { name: "Set up a new run" }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Run again", exact: true }).count(), 0);

    await page.goto(`${url}/next/jobs/failed-index`);
    await page.getByRole("button", { name: "Run again", exact: true }).waitFor();
  }
);

async function verifyJobsWorkflow(page, url, mutations) {
  const downloads = page.getByRole("region", { name: "Downloads", exact: true });
  await downloads.getByText("512 bytes of 1 kB transferred", { exact: false }).waitFor();
  await downloads.getByRole("button", { name: "Stop job…" }).click();
  await page
    .getByRole("dialog")
    .getByText(/partial download can be reused/)
    .waitFor();
  await page.keyboard.press("Escape");

  const running = page.getByRole("region", { name: "Running", exact: true });
  const progress = running.getByRole("progressbar");
  await progress.waitFor();
  const initial = Number(await progress.getAttribute("value"));
  await page.waitForFunction(
    (previous) => Number(document.querySelector(".job-progress progress")?.value) > previous,
    initial
  );
  await page
    .getByRole("navigation")
    .getByRole("link", { name: /Jobs.*active/ })
    .waitFor();
  await running.getByRole("button", { name: "Stop job…" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Keep job" }).waitFor();
  assert.equal(
    await dialog.getByRole("button", { name: "Keep job" }).evaluate((button) => button === document.activeElement),
    true
  );
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await page.screenshot({ path: `${output}/jobs-light.png`, animations: "disabled" });

  let abortPolls = 0;
  await page.route(
    "**/v1/jobs?detail=1",
    (route) => {
      abortPolls += 1;
      return route.abort();
    },
    { times: 1 }
  );
  await advanceAbortedPoll(
    page,
    () => abortPolls,
    (request) => new URL(request.url()).pathname === "/v1/jobs" && request.method() === "GET",
    5_000
  );
  await page.getByText("Lost the connection to WGS Extract").waitFor();
  const topStatus = page.getByRole("banner").getByRole("status");
  await topStatus.getByText("Disconnected", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByText("Lost the connection to WGS Extract").waitFor({ state: "hidden" });
  assert.equal(await topStatus.getByText("Disconnected", { exact: true }).count(), 0);
  assert.equal((await topStatus.textContent())?.trim(), "WGS Extract is ready");
  await page.emulateMedia({ colorScheme: "dark" });
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await page.screenshot({ path: `${output}/jobs-dark.png`, animations: "disabled" });

  await page.getByRole("region", { name: "History" }).getByRole("link", { name: "View result" }).first().click();
  await page.getByRole("heading", { name: "Files made" }).waitFor();
  await page.screenshot({ path: `${output}/result-dark.png`, animations: "disabled" });
  await page.emulateMedia({ colorScheme: "light" });
  await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
  await page.screenshot({ path: `${output}/result-light.png`, animations: "disabled" });
  assert.deepEqual(mutations, []);
  assert.equal((await fetch(`${url}/v1/jobs/missing`, { method: "DELETE" })).status, 404);
}

test(
  "#2684: internal background query probes are hidden by default on Jobs and revealed on toggle",
  { timeout: 45_000 },
  async (t) => {
    const { page, url } = await openBrowser(t);
    page.setDefaultTimeout(15_000);
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "fixture-shell";
    });
    const created = "2026-12-13T00:00:00Z";
    const jobs = [
      { id: "user-running", op: "lineage/y", kind: "job", status: "running", created },
      {
        id: "user-failed",
        op: "ancestry/admixture",
        kind: "job",
        status: "failed",
        created,
        output_count: 0,
        error: { message: "Reference data missing." },
      },
      {
        id: "user-finished",
        op: "lineage/mt",
        kind: "job",
        status: "succeeded",
        created,
        finished: "2026-12-13T00:01:00Z",
        output_count: 1,
      },
      {
        id: "user-query",
        op: "qc/coverage",
        recipe_selector: "quick",
        kind: "query",
        status: "succeeded",
        created,
        finished: "2026-12-13T00:02:00Z",
        inputs: { paths: ["/genomes/byron.cram"] },
        origin: { surface: "person", people: ["Byron"] },
      },
      { id: "probe-ref-status", op: "ref/status", kind: "query", status: "succeeded", created },
      { id: "probe-ref-lib", op: "ref/list", kind: "query", status: "succeeded", created },
      { id: "probe-examples", op: "library/examples/list", kind: "query", status: "succeeded", created },
      { id: "probe-deps-list", op: "tools/list", kind: "query", status: "succeeded", created },
      { id: "probe-deps-check", op: "tools/check", kind: "query", status: "succeeded", created },
      {
        id: "probe-auto-query",
        op: "library/scan",
        kind: "query",
        status: "succeeded",
        created,
        origin: { surface: "automatic" },
      },
      { id: "probe-internal-query", op: "report/diff", kind: "query", status: "succeeded", created },
    ];
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" } } })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { people: [], unassigned: [] } })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));

    await page.goto(`${url}/next/jobs`);
    const running = page.getByRole("region", { name: "Running", exact: true });
    await running.getByRole("article", { name: /Y haplogroup/ }).waitFor();
    const attention = page.getByRole("region", { name: "Needs you", exact: true });
    await attention.getByText("Reference data missing.").waitFor();
    const history = page.getByRole("region", { name: "History", exact: true });
    await history.getByText(/mtDNA haplogroup/).waitFor();
    await history.getByText(/Quick coverage/).waitFor();
    assert.equal(await history.getByRole("listitem").count(), 2);

    // None of the 7 internal background probes appear in History by default.
    assert.equal(await page.getByRole("region", { name: "Background checks" }).count(), 0);
    const toggle = page.getByRole("button", { name: "Show background checks (7)" });
    await toggle.waitFor();
    await toggle.click();

    const probes = page.getByRole("region", { name: "Background checks" });
    await probes.waitFor();
    assert.equal(await probes.getByRole("listitem").count(), 7);
    // History remains focused on user jobs even when background checks are expanded.
    assert.equal(await history.getByRole("listitem").count(), 2);

    await page.getByRole("button", { name: "Hide background checks" }).click();
    assert.equal(await probes.count(), 0);
  }
);

test("#2785: opening a completed job's JobLog fetches once and does not loop", { timeout: 30_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  page.setDefaultTimeout(10_000);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-shell";
  });
  const job = {
    id: "completed-log-once",
    op: "qc/coverage",
    status: "succeeded",
    kind: "job",
    created: "2026-12-16T00:00:00Z",
    finished: "2026-12-16T00:01:00Z",
  };
  let logFetches = 0;
  await page.route(/\/api\/next\/jobs\?detail=1(?:&connect=1)?$/, (route) =>
    route.fulfill({ json: { jobs: [job], complete: true } })
  );
  await page.route("**/api/next/jobs/events", (route) => route.fulfill({ status: 404, body: "not found" }));
  await page.route("**/api/next/jobs/completed-log-once?connect=1", (route) => route.fulfill({ json: job }));
  await page.route("**/api/next/jobs/completed-log-once/outputs", (route) => route.fulfill({ json: { files: [] } }));
  await page.route("**/api/next/jobs/completed-log-once/provenance", (route) =>
    route.fulfill({ json: { provenance: null } })
  );
  await page.route("**/api/next/jobs/completed-log-once/log", (route) => {
    logFetches += 1;
    return route.fulfill({
      status: 200,
      body: "Completed log output\n",
      headers: {
        "x-wgse-log-offset": "21",
        "x-wgse-log-generation": "v1-21-0123456789abcdef0123456789abcdef",
        "x-wgse-full-log": `/next-job-log/completed-log-once/${"B".repeat(43)}`,
      },
    });
  });

  await page.goto(`${url}/next/jobs/completed-log-once`, { waitUntil: "domcontentloaded" });
  await page.getByText("Log", { exact: true }).click();
  const output = page.getByRole("region", { name: "Job output" });
  await output.waitFor();
  assert.equal(await output.textContent(), "Completed log output\n");

  // Wait several frames/timers to verify no reactive $effect loop re-fetches the completed job's log.
  await page.waitForTimeout(500);
  assert.equal(logFetches, 1, "completed job's JobLog must fetch once and not loop");
});

test("#2907 D4: ordinary result status and finish time appear only in the heading", { timeout: 45_000 }, async (t) => {
  const { page, url } = await openBrowser(t);
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "fixture-shell";
  });
  const job = {
    id: "outcome-dedup",
    op: "reads/align",
    status: "succeeded",
    created: "2026-12-15T01:00:00Z",
    started: "2026-12-15T01:00:00Z",
    finished: "2026-12-15T01:01:00Z",
    result: { metrics: {} },
  };
  await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs: [job] } }));
  await page.route("**/api/next/jobs/outcome-dedup?connect=1", (route) => route.fulfill({ json: job }));
  for (const status of ["succeeded", "failed", "interrupted"]) {
    job.status = status;
    await page.goto(`${url}/next/jobs/outcome-dedup`);
    const outcome = page.getByRole("region", { name: "How it went", exact: true });
    await outcome.waitFor();
    // #2907 D4: preserve duration, without a second status or timestamp.
    assert.deepEqual(await outcome.locator("dt").allTextContents(), ["Took"]);
    assert.deepEqual(await outcome.locator("dd").allTextContents(), ["1 min"]);
    assert.equal(await outcome.locator("time").count(), 0);
    assert.equal(await page.locator(`.heading time[datetime="${job.finished}"]`).count(), 1);
    assert.equal(await page.locator(`main time[datetime="${job.finished}"]`).count(), 1);
    const label = { succeeded: "Finished", failed: "Failed", interrupted: "Interrupted" }[status];
    assert.match(await page.locator(".heading").innerText(), new RegExp(label));
  }
  job.started = "";
  job.finished = "";
  await page.goto(`${url}/next/jobs/outcome-dedup`);
  await page.locator(".heading").getByText("Interrupted", { exact: false }).waitFor();
  // #2907 D4: no empty outcome sheet after removing the only duplicated fact.
  assert.equal(await page.getByRole("region", { name: "How it went", exact: true }).count(), 0);
});
