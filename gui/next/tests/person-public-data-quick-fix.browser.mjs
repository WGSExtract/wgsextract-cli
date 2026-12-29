import assert from "node:assert/strict";
import test from "node:test";
import { assertMainFits, launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const kenId = "a".repeat(32);
const kenCramId = "b".repeat(64);
const kenCramPath = "/fixture/ken/ken.cram";

const ladanId = "c".repeat(32);
const staleVcfId = "d".repeat(64);
const staleVcfPath = "/fixture/ladan/significant_cnv_ladan.vcf.gz";
const unsortedBamId = "e".repeat(64);
const unsortedBamPath = "/fixture/ladan/unsorted.bam";
const fastqId = "f".repeat(64);
const fastqPath = "/fixture/ladan/reads.fastq";

function decodeOrigin(header) {
  assert.ok(header, "Expected X-WGSE-Origin header");
  return JSON.parse(decodeURIComponent(header));
}

async function setupRoutes(page, { people, getJobs, getSaved, onEstimate, onStart, onDownload, onDescribe }) {
  await page.addInitScript(() => {
    globalThis.__GFC_API_TOKEN__ = "test-quick-fixes";
  });
  await page.route("**/api/next/settings", (route) =>
    route.fulfill({
      json: {
        remote: false,
        network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
        values: { keep_awake: false },
      },
    })
  );
  await page.route("**/v1/library*", (route) =>
    route.fulfill({ json: { version: "v1", people: people(), unassigned: [], unlisted: [] } })
  );
  await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: getJobs() } }));
  await page.route("**/v1/jobs?source=*", (route) => {
    const source = new URL(route.request().url()).searchParams.get("source");
    const matches = (getSaved?.() ?? []).filter((item) => item.source === source);
    return route.fulfill({ json: { jobs: matches.map(({ summary }) => summary) } });
  });
  await page.route(/\/(?:api\/next|v1)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
    const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
    const saved = (getSaved?.() ?? []).find((item) => item.summary.id === id);
    if (saved) return route.fulfill({ json: { ...saved.summary, result: saved.result } });
    const live = getJobs().find((job) => job.id === id);
    if (live) return route.fulfill({ json: live });
    return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
  });
  await page.route(/\/v1\/jobs\/[^/?]+\/events$/, (route) =>
    route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
  );
  await page.route("**/v1/estimate", async (route) => {
    const body = route.request().postDataJSON();
    const res = onEstimate ? await onEstimate(body, route.request()) : { ready: true, diagnostics: [] };
    return route.fulfill({ status: res.status ?? 200, json: res.json ?? res });
  });
  await page.route(/\/v1\/ops\/.+$/, async (route) => {
    const op = new URL(route.request().url()).pathname.replace(/^\/v1\/ops\//, "");
    if (route.request().method() === "GET") {
      const desc = onDescribe
        ? await onDescribe(op)
        : {
            certification: "Tested",
            command: "fixture",
            op,
            kind: "job",
            summary: op,
            params: {
              properties: { input: { type: "string" }, outdir: { type: "string" }, network: { type: "string" } },
            },
          };
      return route.fulfill({ json: desc });
    }
    if (route.request().method() !== "POST") return route.continue();
    const body = route.request().postDataJSON();
    const res = await onStart(op, body, route.request());
    return route.fulfill({ status: res.status ?? 202, json: res.json ?? res });
  });
  await page.route("**/api/next/references/download", async (route) => {
    const body = route.request().postDataJSON();
    const res = await onDownload(body, route.request());
    return route.fulfill({ status: res.status ?? 200, json: res.json ?? res });
  });
}

test(
  "Person page Find Y-DNA offers inline Review download and run for missing Yleaf data without dead-end Reference data link",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let jobs = [];
    let saved = [];
    const downloadRequests = [];
    const approvedJobId = "11111111-2222-3333-4444-555555555555";

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              ref: "hs38",
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => saved,
      onEstimate: (body) => {
        if (body.op === "lineage/y") {
          return {
            ready: false,
            diagnostics: [
              {
                code: "analysis_data_missing",
                severity: "error",
                message: "Missing local analysis data: yfull positions.",
                download: { kind: "analysis", id: "lineage/y", label: "Yleaf tree and marker tables" },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: 25_588_707,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: () => ({ status: 500, json: { error: { code: "unexpected", message: "Should launch via /download" } } }),
      onDownload: (body, request) => {
        downloadRequests.push({ body, originHeader: request.headers()["x-wgse-origin"] });
        if (!body.approval) {
          return {
            json: {
              consent: {
                mode: "full",
                approval: "approval-token-yfull",
                origins: ["https://github.com"],
                files: ["yfull-ybrowse-positions-14.06.0.tar.gz"],
                folders: ["/library/yleaf/modules"],
                downloadBytes: 25_588_707,
                licences: ["CC-BY-SA (Thomas Krahn / YSEQ)"],
              },
            },
          };
        }
        jobs = [
          {
            id: approvedJobId,
            op: "lineage/y",
            status: "running",
            created: "2026-12-15T10:00:00Z",
            started: "2026-12-15T10:00:01Z",
            inputs: { paths: [kenCramPath] },
          },
        ];
        return { json: { job: { id: approvedJobId } } };
      },
    });

    await page.goto(`${url}/next/people/${slugFor(kenId)}`);
    await page.getByRole("heading", { level: 1, name: "Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name

    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).click();

    const alert = ancestryRegion.getByRole("alert");
    await alert.waitFor();
    await alert.getByText("Required public data is missing", { exact: true }).waitFor();
    await alert.getByText("Yleaf tree and marker tables", { exact: true }).waitFor(); // locator-guard: dynamic — download target label from diagnostic
    assert.equal(
      await alert.getByRole("link", { name: "Reference data", exact: true }).count(),
      0,
      "Must not render dead-end Reference data link for Yleaf analysis data"
    );

    await alert.getByRole("button", { name: "Review download and run…", exact: true }).click();
    const consentDialog = page.getByRole("dialog", { name: "Review download and run" });
    await consentDialog.waitFor();
    await consentDialog.getByText("https://github.com").waitFor(); // locator-guard: dynamic — fixture download origin

    await consentDialog.getByRole("button", { name: "Allow download and run", exact: true }).click();
    await consentDialog.waitFor({ state: "hidden" });

    assert.equal(downloadRequests.length, 2);
    assert.equal(downloadRequests[0].body.kind, "analysis");
    assert.equal(downloadRequests[0].body.id, "lineage/y");
    assert.equal(downloadRequests[1].body.approval, "approval-token-yfull");
    assert.deepEqual(decodeOrigin(downloadRequests[1].originHeader), {
      surface: "person",
      people: ["Ken McDonald"],
    });

    await ancestryRegion.getByRole("link", { name: "View job", exact: true }).waitFor();

    // Complete the job and verify the Y-DNA call renders automatically on the Person card.
    saved = [
      {
        source: kenCramPath,
        summary: { id: approvedJobId, op: "lineage/y", status: "succeeded", finished: "2026-12-15T10:02:00Z" },
        result: { metrics: { haplogroup: "R-M269" }, details: { tree: { name: "YFull", version: "14.06.0" } } },
      },
    ];
    jobs = [{ ...jobs[0], status: "succeeded", finished: "2026-12-15T10:02:00Z" }];
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await ancestryRegion.getByText("R-M269", { exact: true }).waitFor(); // locator-guard: dynamic — fixture haplogroup
    await assertMainFits(page);
  }
);

test(
  "Person page cards offer inline online-only confirmation and inline index rebuild that auto-relaunch on completion",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let jobs = [];
    let indexRebuilt = false;
    const mtStarts = [];
    const coverageStarts = [];
    const indexStarts = [];
    const digest = "d".repeat(64);

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              ref: "hs38",
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "lineage/mt") {
          return {
            ready: true,
            diagnostics: [
              { code: "input_online_only", severity: "warning", path: kenCramPath, message: "File is online only." },
            ],
            online_only_digest: digest,
            online_only_references: ["/cloud/refs/hs38.fa"],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        if (body.op === "qc/coverage" && !indexRebuilt) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "index_stale",
                severity: "error",
                message: "The index is older than ken.cram.",
                path: kenCramPath,
                repair: { op: "reads/index", path: kenCramPath, params: { input: kenCramPath } },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `${op}-job`;
        if (op === "lineage/mt") {
          mtStarts.push({ url: request.url(), body });
          jobs = [
            ...jobs,
            { id, op, status: "running", created: "2026-12-15T10:00:00Z", inputs: { paths: [kenCramPath] } },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "reads/index") {
          indexStarts.push({ body });
          indexRebuilt = true;
          jobs = [
            ...jobs,
            { id, op, status: "succeeded", created: "2026-12-15T10:00:00Z", finished: "2026-12-15T10:00:01Z" },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "qc/coverage") {
          coverageStarts.push({ body });
          jobs = [
            ...jobs,
            { id, op, status: "running", created: "2026-12-15T10:00:02Z", inputs: { paths: [kenCramPath] } },
          ];
          return { status: 202, json: { id } };
        }
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/people/${slugFor(kenId)}`);
    await page.getByRole("heading", { level: 1, name: "Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name

    // 1. Online-only confirmation on Find mtDNA
    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await ancestryRegion.getByRole("button", { name: "Find mtDNA", exact: true }).click();
    await ancestryRegion.getByRole("button", { name: "Download and continue", exact: true }).click();
    const onlineDialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await onlineDialog.waitFor();
    await onlineDialog.getByText("/cloud/refs/hs38.fa").waitFor(); // locator-guard: dynamic — fixture unconfirmed reference path
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().includes("/v1/ops/lineage/mt") && response.request().method() === "POST"
      ),
      onlineDialog.getByRole("button", { name: "Download and continue", exact: true }).click(),
    ]);
    await onlineDialog.waitFor({ state: "hidden" });

    assert.equal(mtStarts.length, 1);
    const mtUrl = new URL(mtStarts[0].url);
    assert.equal(mtUrl.searchParams.get("allow_online_only"), "1");
    assert.equal(mtUrl.searchParams.get("online_only_digest"), digest);

    // 2. Inline Rebuild index on Calculate coverage -> auto-relaunch coverage when repair succeeds
    const coverageRegion = page.getByRole("region", { name: "Coverage", exact: true });
    await coverageRegion.getByRole("button", { name: "Calculate coverage", exact: true }).click();
    const rebuildBtn = coverageRegion.getByRole("button", { name: "Rebuild index", exact: true });
    await rebuildBtn.waitFor();
    const repairLink = coverageRegion.getByRole("link", { name: "Open index repair", exact: true });
    const repairUrl = new URL(await repairLink.getAttribute("href"), page.url());
    assert.ok(repairUrl.pathname.split("/")[4]?.endsWith(slugFor(kenId)));
    assert.ok(repairUrl.pathname.split("/")[5]?.endsWith(slugFor(kenCramId)));
    await rebuildBtn.click();

    await coverageRegion.getByText("Calculating…", { exact: true }).waitFor();
    assert.equal(indexStarts.length, 1);
    assert.deepEqual(indexStarts[0].body, { input: kenCramPath });
    assert.equal(coverageStarts.length, 1);
    assert.deepEqual(coverageStarts[0].body, { input: kenCramPath });
  }
);

test(
  "Review fix offers Rebuild index for stale VCF indexes, inline sort for unsorted BAMs, and actions for uncompressed FASTQs",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let jobs = [];
    const started = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: ladanId,
          name: "Ladan Sample",
          files: [
            {
              id: staleVcfId,
              name: "significant_cnv_ladan.vcf.gz",
              location: staleVcfPath,
              kind: "VCF",
              size_bytes: 120_000,
              status: "needs_fix",
              readiness: {
                index: "stale",
                repairs: [{ op: "vcf/index", path: staleVcfPath, params: { input: staleVcfPath } }],
              },
            },
            {
              id: unsortedBamId,
              name: "unsorted.bam",
              location: unsortedBamPath,
              kind: "BAM",
              size_bytes: 2_000_000,
              status: "needs_fix",
              readiness: {
                coordinate_sorted: false,
                repairs: [{ op: "reads/sort", path: unsortedBamPath, params: { input: unsortedBamPath } }],
              },
            },
            {
              id: fastqId,
              name: "reads.fastq",
              location: fastqPath,
              kind: "FASTQ",
              size_bytes: 500_000,
              status: "needs_fix",
              readiness: {
                fastq_uncompressed: true,
              },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: () => ({
        ready: true,
        diagnostics: [],
        steps: [],
        output_bytes: null,
        temp_bytes: null,
        memory_bytes: null,
        download_bytes: null,
        uncertainty: [],
      }),
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `job-${started.length + 1}`;
        started.push({ op, body, id });
        jobs = [...jobs, { id, op, status: "queued", created: "2026-12-15T10:00:00Z" }];
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/people/${slugFor(ladanId)}`);
    await page.getByRole("heading", { level: 1, name: "Ladan Sample" }).waitFor(); // locator-guard: dynamic — fixture person name

    await page.locator(".person-notice").getByRole("button", { name: "Review fix", exact: true }).click();
    const fixDialog = page.getByRole("dialog", { name: "Review fix" });
    await fixDialog.waitFor();

    // 1. Stale VCF index shows "Rebuild index…" -> confirm dialog -> submits vcf/index!
    const staleRow = fixDialog.locator("li", { hasText: "significant_cnv_ladan.vcf.gz" });
    await staleRow.getByText("Index is older than file", { exact: true }).waitFor();
    await staleRow.getByRole("button", { name: "Rebuild index…", exact: true }).click();
    const confirmDialog = page.getByRole("dialog", { name: "Rebuild the index for this file?" });
    await confirmDialog.waitFor();
    await confirmDialog.getByRole("button", { name: "Rebuild index", exact: true }).click();
    await confirmDialog.waitFor({ state: "hidden" });
    await staleRow.getByText("Index job submitted.").waitFor();
    assert.deepEqual(started[0]?.op, "vcf/index");
    assert.deepEqual(started[0]?.body, { input: staleVcfPath });

    // 2. Unsorted BAM shows inline "Coordinate-sort and index" button right alongside "Open sort repair"
    const bamRow = fixDialog.locator("li", { hasText: "unsorted.bam" });
    await bamRow.getByRole("link", { name: "Open sort repair", exact: true }).waitFor();
    await bamRow.getByRole("button", { name: "Coordinate-sort and index", exact: true }).click();
    await bamRow.getByText("Repair job queued.").waitFor();
    assert.deepEqual(started[1]?.op, "reads/sort");
    assert.deepEqual(started[1]?.body, { input: unsortedBamPath });

    // 3. Uncompressed FASTQ shows actionable tool links + Hide from Library (no buttonless dead-end)
    const fastqRow = fixDialog.locator("li", { hasText: "reads.fastq" });
    await fastqRow.getByRole("link", { name: "Merge FASTQ files", exact: true }).waitFor();
    await fastqRow.getByRole("link", { name: "Align FASTQ", exact: true }).waitFor();
    await fastqRow.getByRole("button", { name: "Hide from Library", exact: true }).waitFor();
  }
);

test(
  "Batch Ancestry proportions resolves analysis_data_missing via unified BatchSheet download consent instead of blocking all people",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let panelInstalled = false;
    let jobs = [];
    const started = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              readiness: { index: "present", coordinate_sorted: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "ancestry/admixture" && !panelInstalled) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "analysis_data_missing",
                severity: "error",
                message: "Missing local analysis data: HGDP+1KG ancestry reference.",
                download: { kind: "analysis", id: "ancestry/admixture", label: "HGDP+1KG ancestry reference" },
              },
            ],
            steps: [],
            output_bytes: 50_000,
            temp_bytes: 0,
            memory_bytes: null,
            download_bytes: 12_000_000,
            wall_time_class: "under_hour",
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: 50_000,
          temp_bytes: 0,
          memory_bytes: null,
          download_bytes: null,
          wall_time_class: "under_hour",
          uncertainty: [],
        };
      },
      onDownload: (body) => {
        assert.equal(body.kind, "ancestry");
        assert.equal(body.id, "hgdp1kg-v1");
        if (!body.approval) {
          return {
            json: {
              consent: {
                mode: "full",
                approval: "ancestry-batch-approval",
                origins: ["https://github.com"],
                files: ["wgsextract-ancestry-hgdp1kg-v1.npz"],
                folders: ["/library/ancestry"],
                downloadBytes: 12_000_000,
              },
            },
          };
        }
        panelInstalled = true;
        return { json: { installed: true } };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || "batch-mix-1";
        started.push({ op, body, id });
        jobs = [...jobs, { id, op, status: "running", created: "2026-12-15T10:00:00Z" }];
        return { status: 202, json: { id } };
      },
    });

    await page.goto(`${url}/next/`);
    await page.locator("nav.sidebar").getByRole("link", { name: "Tasks", exact: true }).click();
    await page.getByRole("button", { name: "Run for several people…", exact: true }).click();
    await page.getByLabel("Analysis", { exact: true }).selectOption("ancestry/admixture");
    await page.getByRole("checkbox", { name: /Ken McDonald/ }).check(); // locator-guard: dynamic — fixture person name
    await page.getByRole("button", { name: "Review batch", exact: true }).click();

    const sheet = page.getByRole("dialog", { name: /Review batch:/ });
    await sheet.waitFor();
    await sheet.getByText(/wgsextract-ancestry-hgdp1kg-v1\.npz/).waitFor(); // locator-guard: dynamic — fixture download filename
    const startBtn = sheet.getByRole("button", { name: "Start 1 job", exact: true }); // locator-guard: dynamic — composed batch job count
    assert.equal(await startBtn.isDisabled(), true, "Start must wait for download consent checkbox");
    await sheet.getByRole("checkbox").check();
    assert.equal(await startBtn.isDisabled(), false);
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/ancestry/admixture") && response.request().method() === "POST"
      ),
      startBtn.click(),
    ]);
    await sheet.waitFor({ state: "hidden" });

    assert.equal(started.length, 1);
    assert.equal(started[0].op, "ancestry/admixture");
    assert.equal(started[0].body.input, kenCramPath);
  }
);

test(
  "Guided Ancestry preflight offers inline one-click Index BAM or CRAM repair and auto-rechecks without leaving the page",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let indexed = false;
    let jobs = [];
    const indexStarts = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "lineage/y" && !indexed) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "index_missing",
                severity: "error",
                message: "Missing CRAM index for ken.cram.",
                path: kenCramPath,
                repair: { op: "reads/index", path: kenCramPath, params: { input: kenCramPath } },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || "repair-job-1";
        if (op === "reads/index") {
          indexStarts.push({ body });
          indexed = true;
          jobs = [
            ...jobs,
            { id, op, status: "succeeded", created: "2026-12-15T10:00:00Z", finished: "2026-12-15T10:00:01Z" },
          ];
        }
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/task/haplogroups/${slugFor(kenId)}/${slugFor(kenCramId)}`);
    const yCard = page.locator('[data-line="y"]');
    const findYBtn = yCard.getByRole("button", { name: "Find Y-DNA haplogroup", exact: true });
    await findYBtn.waitFor();
    assert.equal(await findYBtn.isDisabled(), true);

    const inlineIndexBtn = yCard.getByRole("button", { name: "Index BAM or CRAM", exact: true });
    await inlineIndexBtn.waitFor();
    await yCard.getByRole("link", { name: "Open index repair", exact: true }).waitFor();

    await inlineIndexBtn.click();
    // Simulate refocusing the window mid-repair: must NOT start a duplicate repair job.
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.waitForFunction(() => {
      const btn = document.querySelector('[data-line="y"] button[data-kind="primary"]');
      return btn instanceof globalThis.HTMLButtonElement && !btn.disabled;
    });

    assert.equal(indexStarts.length, 1);
    assert.deepEqual(indexStarts[0].body, { input: kenCramPath });
    assert.match(new URL(page.url()).pathname, /\/next\/task\/haplogroups\//);
  }
);

test(
  "Person page 409 file_online_only preserves server disclosure when follow-up estimate fails, and ref/get catalog hint offers inline Review download",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    const serverDigest = "e".repeat(64);
    let jobs = [];
    let mtAttempts = 0;
    let refInstalled = false;
    const mtRequests = [];
    const downloadRequests = [];
    const coverageStarts = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              ref: "hs38",
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "lineage/mt") {
          // After the 409 refusal, simulate an unavailable follow-up estimate (503).
          if (mtAttempts > 0) {
            return { status: 503, json: { error: { code: "unavailable", message: "Estimate unavailable." } } };
          }
          return {
            ready: true,
            diagnostics: [],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        if (body.op === "qc/coverage" && !refInstalled) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "reference_unconfirmed",
                severity: "error",
                message: "Reference genome hs38 is not installed.",
                repair: {
                  op: "ref/get",
                  path: "/ref/hs38.fa",
                  params: { genome: "hs38" },
                  requires_consent: true,
                },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: 900_000_000,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `${op}-job`;
        if (op === "lineage/mt") {
          mtAttempts += 1;
          mtRequests.push(request.url());
          if (mtAttempts === 1) {
            // Real daemon wire shape (daemon/internal/jobs/record.go): online_only sits at top-level beside error.
            return {
              status: 409,
              json: {
                error: {
                  code: "file_online_only",
                  message: "Make ken.cram available on this device first.",
                },
                online_only: {
                  files: ["ken.cram", "ken.cram.crai"],
                  references: ["/cloud/refs/hs38.fa"],
                  digest: serverDigest,
                },
              },
            };
          }
          jobs = [
            ...jobs,
            { id, op, status: "running", created: "2026-12-15T10:00:00Z", inputs: { paths: [kenCramPath] } },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "qc/coverage") {
          coverageStarts.push(body);
          jobs = [
            ...jobs,
            { id, op, status: "running", created: "2026-12-15T10:01:00Z", inputs: { paths: [kenCramPath] } },
          ];
          return { status: 202, json: { id } };
        }
        return { status: 202, json: { id } };
      },
      onDownload: (body) => {
        downloadRequests.push(body);
        if (!body.approval) {
          return {
            json: {
              consent: {
                mode: "full",
                approval: "ref-hs38-approval",
                origins: ["https://github.com"],
                files: ["hs38.fa.gz"],
                folders: ["/ref/genomes"],
                downloadBytes: 900_000_000,
              },
            },
          };
        }
        refInstalled = true;
        return { json: { installed: true } };
      },
    });

    await page.goto(`${url}/next/people/${slugFor(kenId)}`);
    await page.getByRole("heading", { level: 1, name: "Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name

    // 1. 409 file_online_only preserves server files/references/digest even when follow-up estimate returns 503.
    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await ancestryRegion.getByRole("button", { name: "Find mtDNA", exact: true }).click();
    await ancestryRegion.getByRole("button", { name: "Download and continue", exact: true }).click();
    const onlineDialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await onlineDialog.waitFor();
    await onlineDialog.getByText(/ken\.cram, ken\.cram\.crai/).waitFor(); // locator-guard: dynamic — fixture online-only filenames
    await onlineDialog.getByText("/cloud/refs/hs38.fa").waitFor(); // locator-guard: dynamic — fixture unconfirmed reference path
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().includes("/v1/ops/lineage/mt") && response.request().method() === "POST"
      ),
      onlineDialog.getByRole("button", { name: "Download and continue", exact: true }).click(),
    ]);
    await onlineDialog.waitFor({ state: "hidden" });
    assert.equal(mtRequests.length, 2);
    const retryUrl = new URL(mtRequests[1]);
    assert.equal(retryUrl.searchParams.get("allow_online_only"), "1");
    assert.equal(retryUrl.searchParams.get("online_only_digest"), serverDigest);

    // 2. reference_unconfirmed with consent-required ref/get catalog hint offers inline Review download… -> installs -> relaunches coverage!
    const coverageRegion = page.getByRole("region", { name: "Coverage", exact: true });
    await coverageRegion.getByRole("button", { name: "Calculate coverage", exact: true }).click();
    await coverageRegion.getByRole("button", { name: "Review download…", exact: true }).click();
    const refDialog = page.getByRole("dialog", { name: /hs38/ });
    await refDialog.waitFor();
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/qc/coverage") && response.request().method() === "POST"
      ),
      refDialog.getByRole("button", { name: "Allow and download", exact: true }).click(),
    ]);
    assert.equal(downloadRequests[0].kind, "reference");
    assert.equal(downloadRequests[0].id, "hs38");
    assert.equal(coverageStarts.length, 1);
    assert.deepEqual(coverageStarts[0], { input: kenCramPath });
  }
);

test(
  "Person coverage file switch mid-POST recovers without duplicate launch, and copy-producing reads/sort retires active state without auto-retrying",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    const fileAId = "1".repeat(64);
    const fileBId = "2".repeat(64);
    const fileAPath = "/fixture/ken/fileA.cram";
    const fileBPath = "/fixture/ken/fileB.cram";

    let jobs = [];
    let fileAIndexed = false;
    let fileARepairJobId = "";
    let fileARepairGetCount = 0;
    let releaseRepairStart;
    const repairStartGate = new Promise((resolve) => {
      releaseRepairStart = resolve;
    });
    const indexStarts = [];
    const coverageStarts = [];
    const sortStarts = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: fileAId,
              name: "fileA.cram",
              location: fileAPath,
              kind: "CRAM",
              size_bytes: 8_000_000_000,
              status: "ready",
              build: "GRCh38",
            },
            {
              id: fileBId,
              name: "fileB.cram",
              location: fileBPath,
              kind: "CRAM",
              size_bytes: 8_000_000_000,
              status: "ready",
              build: "GRCh38",
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "qc/coverage" && body.params.input === fileAPath && !fileAIndexed) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "index_stale",
                severity: "error",
                message: "Stale index on fileA.cram.",
                path: fileAPath,
                repair: { op: "reads/index", path: fileAPath, params: { input: fileAPath } },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        if (body.op === "qc/coverage" && body.params.input === fileBPath) {
          return {
            ready: false,
            diagnostics: [
              {
                code: "alignment_not_coordinate_sorted",
                severity: "error",
                message: "fileB.cram is not sorted.",
                path: fileBPath,
                repair: { op: "reads/sort", path: fileBPath, params: { input: fileBPath } },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: async (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `${op}-job`;
        if (op === "reads/index") {
          fileARepairJobId = id;
          indexStarts.push(body);
          await repairStartGate;
          fileAIndexed = true;
          jobs = [
            ...jobs,
            { id, op, status: "succeeded", created: "2026-12-15T10:00:00Z", finished: "2026-12-15T10:00:01Z" },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "reads/sort") {
          sortStarts.push(body);
          jobs = [
            ...jobs,
            { id, op, status: "succeeded", created: "2026-12-15T10:00:02Z", finished: "2026-12-15T10:00:03Z" },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "qc/coverage") {
          coverageStarts.push(body);
          jobs = [
            ...jobs,
            { id, op, status: "running", created: "2026-12-15T10:00:04Z", inputs: { paths: [body.input] } },
          ];
          return { status: 202, json: { id } };
        }
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    // Inject one transient 503 on the first status GET for fileA's repair job to prove
    // InlineRepairAction keeps the reservation, retries on focus, and finishes without a second POST.
    await page.route(/\/(?:api\/next|v1)\/jobs\/(?!events(?:\?|$))[^/?]+(?:\?.*)?$/, (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
      if (id && id === fileARepairJobId && fileARepairGetCount === 0) {
        fileARepairGetCount += 1;
        return route.fulfill({
          status: 503,
          json: { error: { code: "unavailable", message: "Transient status check failure." } },
        });
      }
      return route.fallback();
    });

    await page.goto(`${url}/next/people/${slugFor(kenId)}`);
    await page.getByRole("heading", { level: 1, name: "Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name

    const coverageRegion = page.getByRole("region", { name: "Coverage", exact: true });
    // 1. Trigger stale index on fileA and click Rebuild index; wait until POST is in flight (held by repairStartGate).
    await coverageRegion.getByRole("button", { name: "Calculate coverage", exact: true }).click();
    const rebuildBtn = coverageRegion.getByRole("button", { name: "Rebuild index", exact: true });
    await rebuildBtn.waitFor();
    await Promise.all([
      page.waitForRequest((request) => request.url().endsWith("/v1/ops/reads/index") && request.method() === "POST"),
      rebuildBtn.click(),
    ]);

    // 2. Switch dropdown to fileB mid-POST: fileB must have no leaked error or launch from fileA.
    await coverageRegion.getByRole("combobox").selectOption(fileBId);
    assert.equal(coverageStarts.length, 0);
    await coverageRegion.getByRole("button", { name: "Calculate coverage", exact: true }).click();

    // 3. fileB hits alignment_not_coordinate_sorted -> copy-producing reads/sort finishes with Done + View job
    //    and NEVER auto-retries coverage against the old unsorted input.
    const sortBtn = coverageRegion.getByRole("button", { name: "Coordinate-sort and index", exact: true });
    await sortBtn.waitFor();
    await sortBtn.click();
    await coverageRegion.getByText("Done", { exact: true }).waitFor();
    await coverageRegion.getByRole("link", { name: "View job", exact: true }).waitFor();
    assert.equal(sortStarts.length, 1);
    assert.deepEqual(sortStarts[0], { input: fileBPath });
    assert.equal(
      coverageStarts.length,
      0,
      "Copy-producing reads/sort must never auto-retry coverage on the old unsorted input"
    );

    // 4. Switch dropdown BACK to fileA while fileA's reads/index POST is still in flight:
    //    must re-attach to the reserved submission (disabled Checking file…) with ZERO duplicate POST,
    //    then complete and auto-relaunch coverage on fileA only!
    await coverageRegion.getByRole("combobox").selectOption(fileAId);
    assert.equal(await coverageRegion.getByRole("button", { name: "Rebuild index", exact: true }).count(), 0);
    await coverageRegion.getByRole("button", { name: "Checking file…", exact: true }).waitFor();
    releaseRepairStart();

    // First GET returns 503 -> shows uncertain notice without offering duplicate launch -> focus triggers retry -> completes!
    await coverageRegion.getByText("Couldn’t confirm the index job started.", { exact: true }).waitFor();
    assert.equal(await coverageRegion.getByRole("button", { name: "Rebuild index", exact: true }).count(), 0);
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));

    await coverageRegion.getByText("Calculating…", { exact: true }).waitFor();
    assert.equal(fileARepairGetCount, 1);
    assert.equal(
      indexStarts.length,
      1,
      "Switching back mid-POST or recovering from 503 GET must never submit a duplicate reads/index job"
    );
    assert.equal(coverageStarts.length, 1);
    assert.deepEqual(coverageStarts[0], { input: fileAPath });
  }
);

test(
  "Switching a person's primary file while Find Y-DNA estimate is outstanding never leaks file A's error onto file B",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    const fileAId = "3".repeat(64);
    const fileBId = "4".repeat(64);
    const fileAPath = "/fixture/ken/primaryA.cram";
    const fileBPath = "/fixture/ken/primaryB.cram";

    let primaryIsB = false;
    let jobs = [];
    let releaseEstimateA;
    const estimateAGate = new Promise((resolve) => {
      releaseEstimateA = resolve;
    });
    const started = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: fileAId,
              name: "primaryA.cram",
              location: fileAPath,
              kind: "CRAM",
              size_bytes: 8_000_000_000,
              status: "ready",
              build: "GRCh38",
              primary: !primaryIsB,
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
            {
              id: fileBId,
              name: "primaryB.cram",
              location: fileBPath,
              kind: "CRAM",
              size_bytes: 8_000_000_000,
              status: "ready",
              build: "GRCh38",
              primary: primaryIsB,
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: async (body) => {
        if (body.op === "lineage/y" && body.params.input === fileAPath) {
          await estimateAGate;
          return {
            ready: false,
            diagnostics: [
              {
                code: "analysis_data_missing",
                severity: "error",
                message: "Missing local analysis data for primaryA.cram.",
                download: { kind: "analysis", id: "lineage/y", label: "Yleaf tree and marker tables" },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || "y-job-b";
        started.push({ op, body, id });
        jobs = [
          ...jobs,
          { id, op, status: "running", created: "2026-12-15T10:00:00Z", inputs: { paths: [body.input] } },
        ];
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.route("**/v1/library/people/*/primary", (route) => {
      primaryIsB = true;
      return route.fulfill({ json: { version: "v2" } });
    });

    await page.goto(`${url}/next/people/${slugFor(kenId)}`);
    await page.getByRole("heading", { level: 1, name: "Ken McDonald" }).waitFor(); // locator-guard: dynamic — fixture person name

    const ancestryRegion = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    // Start Find Y-DNA on primaryA.cram (estimate held open) and track its exact response deterministically.
    const estimateAResponse = page.waitForResponse(
      (response) =>
        response.url().endsWith("/v1/estimate") && response.request().postDataJSON()?.params?.input === fileAPath
    );
    await ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).click();
    await ancestryRegion.getByText("Starting…", { exact: true }).waitFor();

    // Switch primary file to primaryB.cram via the real UI action and wait for its Default badge before releasing primaryA.
    const primaryBRow = page.locator(".source-files > li").filter({ hasText: "primaryB.cram" });
    await primaryBRow.getByLabel("Actions for primaryB.cram").click(); // locator-guard: dynamic — fixture filename
    await Promise.all([
      page.waitForResponse((response) => response.url().includes("/v1/library") && response.status() === 200),
      primaryBRow.getByRole("button", { name: "Set as default", exact: true }).click(),
    ]);
    await primaryBRow.getByText("Default", { exact: true }).waitFor();

    // Resolve primaryA's estimate with an error and deterministically await its response.
    releaseEstimateA();
    await estimateAResponse;

    // primaryB.cram must NOT display primaryA's error and must launch cleanly for primaryB.cram!
    await ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).waitFor();
    assert.equal(await ancestryRegion.getByRole("alert").count(), 0);
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/ops/lineage/y") && response.request().method() === "POST"
      ),
      ancestryRegion.getByRole("button", { name: "Find Y-DNA", exact: true }).click(),
    ]);
    assert.equal(started.length, 1);
    assert.equal(started[0].body.input, fileBPath);
  }
);

test(
  "#2737/#2888: Review fix queues the server vcf/sort (new_copy: true) repair inline for uncompressed VCFs whose compressed copy name is taken, and offers no refusing fix",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    const mahyarId = "5".repeat(32);
    const blocker = "A compressed file with this name already exists. It won't be replaced.";
    const sortedExistsBlocker = "A sorted file with this name already exists. It won't be replaced.";
    const unwritableBlocker = "The file's folder isn't writable.";
    const vcfFiles = [
      {
        id: "6".repeat(64),
        name: "204f661a-ba12-40f4-b815-3acacfa73852.buildcheck_VEP.ann.vcf",
        location: "/fixture/mahyar/204f661a-ba12-40f4-b815-3acacfa73852.buildcheck_VEP.ann.vcf",
      },
      {
        id: "7".repeat(64),
        name: "high_impact_variants.vcf",
        location: "/fixture/mahyar/high_impact_variants.vcf",
      },
      {
        id: "8".repeat(64),
        name: "nucleus_dna_download.vcf",
        location: "/fixture/mahyar/nucleus_dna_download.vcf",
      },
    ];
    const fallbackVcfFiles = [
      {
        id: "9".repeat(64),
        name: "already_sorted.vcf",
        location: "/fixture/mahyar/already_sorted.vcf",
        blocker: sortedExistsBlocker,
      },
      {
        id: "a".repeat(64),
        name: "readonly_folder.vcf",
        location: "/fixture/readonly/readonly_folder.vcf",
        blocker: unwritableBlocker,
      },
      {
        // #2888: a compressed-copy conflict without a server repair must not get a synthesized sort button.
        id: "e".repeat(63) + "1",
        name: "compressed_name_taken.vcf",
        location: "/fixture/mahyar/compressed_name_taken.vcf",
        blocker,
      },
      {
        // #2888: both copy names taken by unconfirmed files; readiness sends guidance and no repair.
        id: "b".repeat(64),
        name: "both_names_taken.vcf",
        location: "/fixture/mahyar/both_names_taken.vcf",
        blocker:
          "Other files or indexes already use this file's compressed and sorted copy names, and none could be confirmed as a copy of it. Move or rename them to make a new copy.",
      },
    ];
    // #2888: a verified compressed copy covers its plain source, so Review fix doesn't list the source.
    const coveredVcf = {
      id: "c".repeat(64),
      name: "covered.vcf",
      location: "/fixture/mahyar/covered.vcf",
      kind: "VCF",
      size_bytes: 120_000,
      status: "ready",
      compressed_copy_id: "d".repeat(64),
      readiness: { plain_vcf: true },
    };
    const coveredCopy = {
      id: "d".repeat(64),
      name: "covered.vcf.gz",
      location: "/fixture/mahyar/covered.vcf.gz",
      kind: "VCF",
      size_bytes: 40_000,
      status: "ready",
      readiness: { index: "present" },
    };
    const onlineDigest = "f".repeat(64);
    const refUnconfirmedDigest = "e".repeat(64);
    let jobs = [];
    const started = [];
    let file2Attempts = 0;
    let libraryReads = 0;

    await setupRoutes(page, {
      people: () => {
        libraryReads += 1;
        return [
          {
            id: mahyarId,
            name: "Mahyar",
            files: [
              ...vcfFiles.map((file) => ({
                ...file,
                kind: "VCF",
                size_bytes: 250_000,
                status: "needs_fix",
                readiness: {
                  index_blocker: blocker,
                  repairs: [{ op: "vcf/sort", path: file.location, params: { input: file.location, new_copy: true } }],
                },
              })),
              coveredVcf,
              coveredCopy,
              ...fallbackVcfFiles.map((file) => ({
                id: file.id,
                name: file.name,
                location: file.location,
                kind: "VCF",
                size_bytes: 120_000,
                status: "needs_fix",
                readiness: {
                  index_blocker: file.blocker,
                },
              })),
            ],
          },
        ];
      },
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "vcf/sort" && body.params.input === vcfFiles[2].location) {
          return {
            ready: true,
            diagnostics: [
              {
                code: "input_online_only",
                severity: "warning",
                path: vcfFiles[2].location,
                message: "File is online only.",
              },
            ],
            online_only_digest: onlineDigest,
            online_only_references: [],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `vcf-sort-${started.length + 1}`;
        // File 2 first attempt returns structured 409 reference_unconfirmed to prove InlineRepairAction handles it.
        if (op === "vcf/sort" && body.input === vcfFiles[1].location && file2Attempts === 0) {
          file2Attempts += 1;
          return {
            status: 409,
            json: {
              error: {
                code: "reference_unconfirmed",
                message: "Reference folder is online only.",
              },
              online_only: {
                files: [],
                references: ["/cloud/refs/genomes"],
                digest: refUnconfirmedDigest,
              },
            },
          };
        }
        // The ready covered.vcf.gz copy gets the person's automatic sex check; it isn't a repair.
        if (op === "library/facts/detect-sex") return { status: 202, json: { id } };
        started.push({
          op,
          body,
          id,
          url: request.url(),
          origin: decodeOrigin(request.headers()["x-wgse-origin"]),
        });
        jobs = [...jobs, { id, op, status: "queued", created: "2026-12-15T10:00:00Z" }];
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/people/${slugFor(mahyarId)}`);
    await page.getByRole("heading", { level: 1, name: "Mahyar" }).waitFor(); // locator-guard: dynamic — fixture person name
    const personPath = new URL(page.url()).pathname;
    assert.match(personPath, /^\/next\/people\/mahyar-/);

    await page.locator(".person-notice").getByRole("button", { name: "Review fix", exact: true }).click();
    const fixDialog = page.getByRole("dialog", { name: "Review fix" });
    await fixDialog.waitFor();

    // Sorted-destination-exists and unwritable-folder blockers keep the tool-form fallback (no inline Sort and index).
    for (const fallback of fallbackVcfFiles) {
      const fallbackRow = fixDialog.locator("li", { hasText: fallback.name });
      await fallbackRow.getByText(fallback.blocker, { exact: true }).waitFor(); // locator-guard: dynamic — fixture index_blocker message
      assert.equal(await fallbackRow.getByRole("button", { name: "Sort and index", exact: true }).count(), 0);
      await fallbackRow.getByRole("link", { name: "Sort & index", exact: true }).waitFor();
    }
    assert.equal(await fixDialog.locator("li", { hasText: coveredVcf.name }).count(), 0);

    // Queue file 1 inline: stays inside Review fix, queues vcf/sort with new_copy: true, shows queued -> running -> Done.
    const row1 = fixDialog.locator("li", { hasText: vcfFiles[0].name });
    await row1.getByText(blocker, { exact: true }).waitFor(); // locator-guard: dynamic — fixture index_blocker message
    await row1.getByRole("link", { name: "Review VCF sort", exact: true }).waitFor();
    await row1.getByRole("button", { name: "Hide from Library", exact: true }).waitFor();
    await row1.getByRole("button", { name: "Sort and index", exact: true }).click();
    await row1.getByText("Sort and index queued.", { exact: true }).waitFor();
    await row1.getByRole("link", { name: "View job", exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, personPath, "Clicking Sort and index must never navigate away");

    // File 2 hits structured 409 reference_unconfirmed -> prompts inline OnlineOnlyDialog -> submits with digest!
    const row2 = fixDialog.locator("li", { hasText: vcfFiles[1].name });
    await row2.getByRole("button", { name: "Sort and index", exact: true }).click();
    const refOnlineDialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await refOnlineDialog.waitFor();
    await refOnlineDialog.getByText("/cloud/refs/genomes").waitFor(); // locator-guard: dynamic — fixture unconfirmed reference path
    await Promise.all([
      page.waitForResponse(
        (response) =>
          response.url().includes("/v1/ops/vcf/sort") &&
          response.request().method() === "POST" &&
          response.status() === 202
      ),
      refOnlineDialog.getByRole("button", { name: "Download and continue", exact: true }).click(),
    ]);
    await refOnlineDialog.waitFor({ state: "hidden" });
    await row2.getByText("Sort and index queued.", { exact: true }).waitFor();
    await row2.getByRole("link", { name: "View job", exact: true }).waitFor();

    // File 3 is cloud online-only: Escape cancels cleanly, re-click prompts again, confirming submits with digest.
    const row3 = fixDialog.locator("li", { hasText: vcfFiles[2].name });
    await row3.getByRole("button", { name: "Sort and index", exact: true }).click();
    const onlineDialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await onlineDialog.waitFor();
    await page.keyboard.press("Escape");
    await onlineDialog.waitFor({ state: "hidden" });
    await row3.getByRole("button", { name: "Sort and index", exact: true }).click();
    await onlineDialog.waitFor();
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().includes("/v1/ops/vcf/sort") && response.request().method() === "POST"
      ),
      onlineDialog.getByRole("button", { name: "Download and continue", exact: true }).click(),
    ]);
    await onlineDialog.waitFor({ state: "hidden" });
    await row3.getByText("Sort and index queued.", { exact: true }).waitFor();
    await row3.getByRole("link", { name: "View job", exact: true }).waitFor();

    // Verify all 3 jobs queued with non-overwriting new_copy: true and person origin, without leaving Review fix.
    assert.equal(new URL(page.url()).pathname, personPath);
    assert.equal(await fixDialog.isVisible(), true);
    assert.equal(started.length, 3);
    for (let i = 0; i < 3; i += 1) {
      assert.equal(started[i].op, "vcf/sort");
      assert.deepEqual(started[i].body, { input: vcfFiles[i].location, new_copy: true });
      assert.deepEqual(started[i].origin, { surface: "library", people: ["Mahyar"] });
    }
    const refUrl = new URL(started[1].url);
    assert.equal(refUrl.searchParams.get("allow_online_only"), "1");
    assert.equal(refUrl.searchParams.get("online_only_digest"), refUnconfirmedDigest);
    const onlineUrl = new URL(started[2].url);
    assert.equal(onlineUrl.searchParams.get("allow_online_only"), "1");
    assert.equal(onlineUrl.searchParams.get("online_only_digest"), onlineDigest);

    // Transition job 1 queued -> running -> succeeded and verify inline status updates + Library refresh.
    const readsBeforeFinish = libraryReads;
    jobs = jobs.map((job, idx) => (idx === 0 ? { ...job, status: "running" } : job));
    await row1.getByText("Running", { exact: true }).waitFor();

    const libraryRefresh = page.waitForResponse(
      (response) => response.url().includes("/v1/library") && response.status() === 200
    );
    jobs = jobs.map((job, idx) =>
      idx === 0 ? { ...job, status: "succeeded", finished: "2026-12-15T10:01:00Z" } : job
    );
    await row1.getByText("Done", { exact: true }).waitFor();
    await row1.getByRole("link", { name: "View job", exact: true }).waitFor();
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await libraryRefresh;
    assert.ok(libraryReads > readsBeforeFinish, "Library must refresh when queued vcf/sort completes");
    assert.equal(started.length, 3, "Completed copy-producing vcf/sort must never auto-relaunch");
  }
);

test(
  "InlineRepairAction holds interaction guard while OnlineOnlyDialog is open across focus refresh and releases on Cancel/Escape",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let yEstimates = 0;
    const onlineDigest = "d".repeat(64);
    const indexStarts = [];

    await setupRoutes(page, {
      people: () => [
        {
          id: kenId,
          name: "Ken McDonald",
          files: [
            {
              id: kenCramId,
              name: "ken.cram",
              location: kenCramPath,
              kind: "CRAM",
              size_bytes: 14_000_000_000,
              status: "ready",
              build: "GRCh38",
              sex_evidence: { value: "Male", method: "read depth", confidence: "high", declared: true },
            },
          ],
        },
      ],
      getJobs: () => [],
      getSaved: () => [],
      onEstimate: (body) => {
        if (body.op === "lineage/y") {
          yEstimates += 1;
          return {
            ready: false,
            diagnostics: [
              {
                code: "index_missing",
                severity: "error",
                message: "Missing CRAM index for ken.cram.",
                path: kenCramPath,
                repair: { op: "reads/index", path: kenCramPath, params: { input: kenCramPath } },
              },
            ],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        if (body.op === "reads/index") {
          return {
            ready: true,
            diagnostics: [
              { code: "input_online_only", severity: "warning", path: kenCramPath, message: "File is online only." },
            ],
            online_only_digest: onlineDigest,
            online_only_references: [],
            steps: [],
            output_bytes: null,
            temp_bytes: null,
            memory_bytes: null,
            download_bytes: null,
            uncertainty: [],
          };
        }
        return {
          ready: true,
          diagnostics: [],
          steps: [],
          output_bytes: null,
          temp_bytes: null,
          memory_bytes: null,
          download_bytes: null,
          uncertainty: [],
        };
      },
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || "repair-online-guard";
        indexStarts.push({ op, body, url: request.url() });
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/task/haplogroups/${slugFor(kenId)}/${slugFor(kenCramId)}`);
    const yCard = page.locator('[data-line="y"]');
    const inlineIndexBtn = yCard.getByRole("button", { name: "Index BAM or CRAM", exact: true });
    await inlineIndexBtn.waitFor();
    const estimatesBeforeDialog = yEstimates;

    // Open OnlineOnlyDialog inside guided preflight -> focus refresh must be suppressed while dialog is open!
    await inlineIndexBtn.click();
    const onlineDialog = page.getByRole("dialog", { name: "Download online-only file?" });
    await onlineDialog.waitFor();
    await page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus")));
    await page.waitForTimeout(300);
    assert.equal(await onlineDialog.isVisible(), true, "Focus refresh must not unmount an open OnlineOnlyDialog");
    assert.equal(
      yEstimates,
      estimatesBeforeDialog,
      "Guided preflight must not re-estimate while OnlineOnlyDialog is open"
    );

    // Cancel clears pendingOnlineOnly and releases the interaction guard so focus refresh resumes.
    await onlineDialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await onlineDialog.waitFor({ state: "hidden" });
    await Promise.all([
      page.waitForResponse(
        (response) => response.url().endsWith("/v1/estimate") && response.request().postDataJSON()?.op === "lineage/y"
      ),
      page.evaluate(() => globalThis.dispatchEvent(new globalThis.Event("focus"))),
    ]);
    assert.ok(yEstimates > estimatesBeforeDialog, "Closing OnlineOnlyDialog via Cancel must release interaction guard");
    assert.equal(indexStarts.length, 0);
  }
);

test(
  "Stale index offers Verify index + Rebuild index inline and in Review fix, clears warning on valid verify, and highlights Rebuild on failed verify",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let vcfStale = true;
    let jobs = [];
    const started = [];
    const missingVcfId = "3".repeat(64);
    const missingVcfPath = "/fixture/missing.vcf.gz";
    const staleCramId = "4".repeat(64);
    const staleCramPath = "/fixture/corrupt_stale.cram";

    await setupRoutes(page, {
      people: () => [
        {
          id: ladanId,
          name: "Ladan Sample",
          files: [
            {
              id: staleVcfId,
              name: "significant_cnv_ladan.vcf.gz",
              location: staleVcfPath,
              kind: "VCF",
              size_bytes: 120_000,
              status: vcfStale ? "needs_fix" : "ready",
              readiness: {
                index: vcfStale ? "stale" : "present",
                ...(vcfStale
                  ? { repairs: [{ op: "vcf/index", path: staleVcfPath, params: { input: staleVcfPath } }] }
                  : {}),
              },
            },
            {
              id: staleCramId,
              name: "corrupt_stale.cram",
              location: staleCramPath,
              kind: "CRAM",
              size_bytes: 2_000_000,
              status: "needs_fix",
              readiness: {
                index: "stale",
                coordinate_sorted: true,
                repairs: [{ op: "reads/index", path: staleCramPath, params: { input: staleCramPath } }],
              },
            },
            {
              id: missingVcfId,
              name: "missing.vcf.gz",
              location: missingVcfPath,
              kind: "VCF",
              size_bytes: 90_000,
              status: "needs_fix",
              readiness: {
                index: "missing",
                repairs: [{ op: "vcf/index", path: missingVcfPath, params: { input: missingVcfPath } }],
              },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: () => ({
        ready: true,
        diagnostics: [],
        steps: [],
        output_bytes: null,
        temp_bytes: null,
        memory_bytes: null,
        download_bytes: null,
        uncertainty: [],
      }),
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `verify-job-${started.length + 1}`;
        started.push({ op, body, id });
        if (op === "vcf/index" && body.verify === true) {
          vcfStale = false;
          jobs = [
            ...jobs,
            { id, op, status: "succeeded", created: "2026-12-15T10:00:00Z", finished: "2026-12-15T10:00:01Z" },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "reads/index" && body.verify === true) {
          jobs = [
            ...jobs,
            {
              id,
              op,
              status: "failed",
              error: {
                message:
                  "Index verification failed for corrupt_stale.cram: CRAM index points past the end of the CRAM file.",
              },
              created: "2026-12-15T10:00:02Z",
              finished: "2026-12-15T10:00:03Z",
            },
          ];
          return { status: 202, json: { id } };
        }
        jobs = [...jobs, { id, op, status: "queued", created: "2026-12-15T10:00:04Z" }];
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/people/${slugFor(ladanId)}`);
    await page.getByRole("heading", { level: 1, name: "Ladan Sample" }).waitFor(); // locator-guard: dynamic — fixture person name

    // 1. Missing index file row must NOT offer Verify index!
    const missingRow = page.locator(".source-files > li", { hasText: "missing.vcf.gz" });
    await missingRow.getByText("Needs index", { exact: true }).waitFor();
    assert.equal(await missingRow.getByRole("button", { name: "Verify index", exact: true }).count(), 0);

    // 2. Stale VCF row offers Verify index (primary) + Rebuild index + explanatory hint.
    const staleVcfRow = page.locator(".source-files > li", { hasText: "significant_cnv_ladan.vcf.gz" });
    await staleVcfRow.getByText("Index is older than file", { exact: true }).waitFor();
    await staleVcfRow
      .getByText(
        "Copying or moving files can change timestamps even when the index still matches. Verify tests the existing index in ~1 second before rebuilding.",
        { exact: true }
      )
      .waitFor();
    const verifyVcfBtn = staleVcfRow.getByRole("button", { name: "Verify index", exact: true });
    assert.equal(await verifyVcfBtn.getAttribute("data-kind"), "primary");
    await staleVcfRow.getByRole("button", { name: "Rebuild index", exact: true }).waitFor();

    // Clicking Verify index on valid stale VCF refreshes Library and clears stale-index warning!
    await verifyVcfBtn.click();
    await staleVcfRow.getByText("Ready", { exact: true }).waitFor();
    assert.equal(await staleVcfRow.getByText("Index is older than file", { exact: true }).count(), 0);
    assert.deepEqual(started[0]?.op, "vcf/index");
    assert.deepEqual(started[0]?.body, { input: staleVcfPath, verify: true });

    // 3. Failed Verify index on corrupt stale CRAM surfaces diagnostic message and highlights Rebuild index!
    const staleCramRow = page.locator(".source-files > li", { hasText: "corrupt_stale.cram" });
    const verifyCramBtn = staleCramRow.getByRole("button", { name: "Verify index", exact: true });
    await verifyCramBtn.click();
    await staleCramRow
      .getByText("Index verification failed for corrupt_stale.cram: CRAM index points past the end of the CRAM file.") // locator-guard: dynamic — fixture error message from mock verify failure
      .waitFor();
    const rebuildCramBtn = staleCramRow.getByRole("button", { name: "Rebuild index", exact: true });
    assert.equal(await rebuildCramBtn.getAttribute("data-kind"), "primary");
    await rebuildCramBtn.click();
    await staleCramRow.getByText("Index job submitted.").waitFor();
    const indexStarts = started.filter(({ op }) => op === "vcf/index" || op === "reads/index");
    assert.deepEqual(indexStarts[0]?.op, "vcf/index");
    assert.deepEqual(indexStarts[0]?.body, { input: staleVcfPath, verify: true });
    assert.deepEqual(indexStarts[1]?.op, "reads/index");
    assert.deepEqual(indexStarts[1]?.body, { input: staleCramPath, verify: true });
    assert.deepEqual(indexStarts[2]?.op, "reads/index");
    assert.deepEqual(indexStarts[2]?.body, { input: staleCramPath });

    // 4. Review fix also offers Verify index alongside Rebuild index… for stale CRAM, and NOT for missing VCF!
    await page.locator(".person-notice").getByRole("button", { name: "Review fix", exact: true }).click();
    const fixDialog = page.getByRole("dialog", { name: "Review fix" });
    await fixDialog.waitFor();
    const fixCramRow = fixDialog.locator("li", { hasText: "corrupt_stale.cram" });
    await fixCramRow.getByRole("button", { name: "Verify index", exact: true }).waitFor();
    await fixCramRow.getByRole("button", { name: "Rebuild index…", exact: true }).waitFor();
    const fixMissingRow = fixDialog.locator("li", { hasText: "missing.vcf.gz" });
    assert.equal(await fixMissingRow.getByRole("button", { name: "Verify index", exact: true }).count(), 0);
  }
);

test(
  "Verify index distinguishes cancelled and valid-but-not-refreshed outcomes without promoting Rebuild index",
  { timeout: 60_000 },
  async (t) => {
    const url = await startPreview(t);
    const browser = await launchBrowser(t);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(15_000);

    let jobs = [];
    const cancelledBamId = "5".repeat(64);
    const cancelledBamPath = "/fixture/cancel_stale.bam";
    const readonlyVcfId = "6".repeat(64);
    const readonlyVcfPath = "/fixture/readonly_stale.vcf.gz";

    await setupRoutes(page, {
      people: () => [
        {
          id: ladanId,
          name: "Ladan Sample",
          files: [
            {
              id: cancelledBamId,
              name: "cancel_stale.bam",
              location: cancelledBamPath,
              kind: "BAM",
              size_bytes: 1_000_000,
              status: "needs_fix",
              readiness: {
                index: "stale",
                coordinate_sorted: true,
                repairs: [{ op: "reads/index", path: cancelledBamPath, params: { input: cancelledBamPath } }],
              },
            },
            {
              id: readonlyVcfId,
              name: "readonly_stale.vcf.gz",
              location: readonlyVcfPath,
              kind: "VCF",
              size_bytes: 150_000,
              status: "needs_fix",
              readiness: {
                index: "stale",
                repairs: [{ op: "vcf/index", path: readonlyVcfPath, params: { input: readonlyVcfPath } }],
              },
            },
          ],
        },
      ],
      getJobs: () => jobs,
      getSaved: () => [],
      onEstimate: () => ({
        ready: true,
        diagnostics: [],
        steps: [],
        output_bytes: null,
        temp_bytes: null,
        memory_bytes: null,
        download_bytes: null,
        uncertainty: [],
      }),
      onStart: (op, body, request) => {
        const id = request.headers()["x-wgse-job-id"] || `verify-edge-${jobs.length + 1}`;
        if (op === "reads/index" && body.verify === true) {
          jobs = [
            ...jobs,
            { id, op, status: "cancelled", created: "2026-12-15T10:00:00Z", finished: "2026-12-15T10:00:01Z" },
          ];
          return { status: 202, json: { id } };
        }
        if (op === "vcf/index" && body.verify === true) {
          jobs = [
            ...jobs,
            {
              id,
              op,
              status: "succeeded",
              created: "2026-12-15T10:00:02Z",
              finished: "2026-12-15T10:00:03Z",
              result: {
                metrics: {
                  index_valid: true,
                  timestamp_refreshed: false,
                  reason:
                    "Index is valid, but its timestamp could not be updated (read-only filesystem or permission denied).",
                },
              },
            },
          ];
          return { status: 202, json: { id } };
        }
        return { status: 202, json: { id } };
      },
      onDownload: () => ({ status: 500, json: {} }),
    });

    await page.goto(`${url}/next/people/${slugFor(ladanId)}`);
    await page.getByRole("heading", { level: 1, name: "Ladan Sample" }).waitFor(); // locator-guard: dynamic — fixture person name

    // 1. Cancelled verification stays neutral, keeps Verify index primary, and does NOT promote Rebuild index!
    const cancelRow = page.locator(".source-files > li", { hasText: "cancel_stale.bam" });
    await cancelRow.getByRole("button", { name: "Verify index", exact: true }).click();
    await cancelRow.getByText("Index verification was cancelled.", { exact: true }).waitFor();
    assert.equal(
      await cancelRow.getByRole("button", { name: "Verify index", exact: true }).getAttribute("data-kind"),
      "primary"
    );
    assert.equal(
      await cancelRow.getByRole("button", { name: "Rebuild index", exact: true }).getAttribute("data-kind"),
      null
    );

    // 2. Valid-but-not-refreshed surfaces backend explanation and keeps stale status & Rebuild unpromoted!
    const roRow = page.locator(".source-files > li", { hasText: "readonly_stale.vcf.gz" });
    await roRow.getByRole("button", { name: "Verify index", exact: true }).click();
    await roRow
      .getByText("Index is valid, but its timestamp could not be updated (read-only filesystem or permission denied).") // locator-guard: dynamic — fixture backend metric reason
      .waitFor();
    assert.equal(await roRow.getByText("Index is older than file", { exact: true }).count(), 1);
    assert.equal(
      await roRow.getByRole("button", { name: "Rebuild index", exact: true }).getAttribute("data-kind"),
      null
    );

    // 3. Review fix follows refreshed Library readiness dynamically (never hides still-stale files!).
    await page.locator(".person-notice").getByRole("button", { name: "Review fix", exact: true }).click();
    const fixDialog = page.getByRole("dialog", { name: "Review fix" });
    await fixDialog.waitFor();
    const fixRoRow = fixDialog.locator("li", { hasText: "readonly_stale.vcf.gz" });
    await fixRoRow.getByText("Index is older than file", { exact: true }).waitFor();
    await fixRoRow.getByRole("button", { name: "Verify index", exact: true }).click();
    await fixRoRow
      .getByText("Index is valid, but its timestamp could not be updated (read-only filesystem or permission denied).") // locator-guard: dynamic — fixture backend metric reason
      .waitFor();
    // Stale diagnostic and Rebuild index… remain visible because refreshed Library still reports stale.
    await fixRoRow.getByText("Index is older than file", { exact: true }).waitFor();
    await fixRoRow.getByRole("button", { name: "Rebuild index…", exact: true }).waitFor();
  }
);
