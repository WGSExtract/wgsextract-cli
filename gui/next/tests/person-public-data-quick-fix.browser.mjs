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
  await page.route(/\/(?:api\/next|v1)\/jobs\/[^/?]+(?:\?.*)?$/, (route) => {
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
                folders: ["/ref/yleaf/modules"],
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
        if (body.op === "info/calculate-coverage" && !indexRebuilt) {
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
        if (op === "info/calculate-coverage") {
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
                folders: ["/ref/ancestry"],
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
    await page.waitForFunction(() => {
      const btn = document.querySelector('[data-line="y"] button[data-kind="primary"]');
      return btn instanceof globalThis.HTMLButtonElement && !btn.disabled;
    });

    assert.equal(indexStarts.length, 1);
    assert.deepEqual(indexStarts[0].body, { input: kenCramPath });
    assert.match(new URL(page.url()).pathname, /\/next\/task\/haplogroups\//);
  }
);
