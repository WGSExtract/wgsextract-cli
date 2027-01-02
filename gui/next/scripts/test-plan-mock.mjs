import { readFileSync } from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { REPO_ROOT } from "./test-plan-schema.mjs";

const clinicalPolicy = JSON.parse(readFileSync(path.join(REPO_ROOT, "policy/defaults/clinical.json"), "utf8"));
const HEALTH_ACKNOWLEDGED_KEY = clinicalPolicy.health_gate.storage_key;
const HEALTH_CONSENT_VERSION = String(clinicalPolicy.health_gate.consent_version);

function substituteTemplates(value, resolvedInputs, workspace, outDir) {
  if (typeof value === "string") {
    return value
      .replaceAll("{{workspace}}", workspace)
      .replaceAll("{{outDir}}", outDir)
      .replace(/\{\{input\.([a-zA-Z][a-zA-Z0-9_.-]*)\}\}/g, (_match, key) => resolvedInputs.values[key] ?? "");
  }
  if (Array.isArray(value)) {
    return value.map((item) => substituteTemplates(item, resolvedInputs, workspace, outDir));
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([k, v]) => [k, substituteTemplates(v, resolvedInputs, workspace, outDir)])
    );
  }
  return value;
}

const TERMINAL_JOB_STATUSES = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
// Single-job detail paths; `/v1/jobs/events` and `/api/next/jobs/events` are the global SSE streams.
const JOB_DETAIL_PATH = /^\/(?:v1|api\/next)\/jobs\/(?!events$)([^/]+)$/;

/** Maps a `/api/next/references/download` body to the operation the daemon starts for it. */
function referenceDownloadOp(body) {
  if (body?.id === "test-genome") return "library/examples/get";
  if (body?.kind === "resource" || body?.kind === "ancestry") return "data/get";
  return "ref/get";
}

const OP_STATUS_RANK = Object.freeze({
  ok: 1,
  submitted: 2,
  running: 3,
  succeeded: 4,
  failed: 4,
  cancelled: 4,
  interrupted: 4,
});

function createAbortError(message = "Test plan run aborted") {
  const error = new Error(message);
  error.name = "AbortError";
  error.code = "ERR_RUN_ABORTED";
  return error;
}

function createOpStatusRecorder(observedOps) {
  return (op, status) => {
    if (!op || !status) return;
    const existing = observedOps.get(op);
    const nextRank = OP_STATUS_RANK[status] ?? 0;
    const existingRank = existing ? (OP_STATUS_RANK[existing] ?? 0) : 0;
    if (existing && nextRank < existingRank) return;
    if (existing && TERMINAL_JOB_STATUSES.has(existing) && !TERMINAL_JOB_STATUSES.has(status)) return;
    observedOps.set(op, status);
  };
}

/**
 * Per-step log of the request bodies the runner verifies: `operation` (POST /v1/ops/<op>),
 * `estimate` (POST /v1/estimate) and `reference` (POST /api/next/references/check or /download).
 * Each record carries the sequence number of its request start, so a boundary taken before an
 * action excludes requests sent earlier even when their responses arrive later. A record exists
 * from request start; `settled` turns true once its response (for `reference`, its body) arrived
 * or the request failed. `failed` marks a request that failed or answered with an HTTP error, and
 * `jobId` says whether a reference request started a job.
 */
function createRequestLog() {
  let sequence = 0;
  const records = [];
  return {
    nextSequence: () => ++sequence,
    boundary: () => sequence,
    add(record) {
      const entry = { settled: true, failed: false, jobId: null, ...record };
      records.push(entry);
      return entry;
    },
    since: (boundary) => records.filter((record) => record.sequence > boundary).map((record) => ({ ...record })),
    clear: () => {
      records.length = 0;
    },
  };
}

/** Returns the request-log fields for a POST the runner verifies, or null for any other path. */
function requestRecordFields(pathname, request) {
  if (pathname.startsWith("/v1/ops/")) {
    const op = decodeURIComponent(pathname.slice("/v1/ops/".length));
    return { kind: "operation", path: pathname, op, payload: requestBody(request) };
  }
  if (pathname === "/v1/estimate") {
    const body = requestBody(request);
    return {
      kind: "estimate",
      path: pathname,
      op: typeof body.op === "string" ? body.op : null,
      payload: body.params ?? {},
    };
  }
  if (pathname === "/api/next/references/check" || pathname === "/api/next/references/download") {
    return { kind: "reference", path: pathname, payload: requestBody(request) };
  }
  return null;
}

function requestBody(request) {
  try {
    return request.postDataJSON() ?? {};
  } catch {
    return {};
  }
}

export const MICROARRAY_FORMAT_LABELS = Object.freeze({
  combined_v3: "CombinedKit v3",
  all: "CombinedKit v5",
  "23andme_v2": "23andMe · v2",
  "23andme_v3": "23andMe · v3",
  "23andme_v4": "23andMe · v4",
  "23andme_v5": "23andMe · v5",
  "23andme_v35": "23andMe · v3+v5",
  "23andme_api": "23andMe · API",
  ancestry_v1: "AncestryDNA · v1",
  ancestry_v2ab: "AncestryDNA · v2ab",
  ancestry_v2cd: "AncestryDNA · v2cd",
  ancestry_v2e: "AncestryDNA · v2e",
  ftdna_v1_affy: "FamilyTreeDNA · v1",
  ftdna_v2: "FamilyTreeDNA · v2",
  ftdna_v3: "FamilyTreeDNA · v3",
  ftdna_v4: "FamilyTreeDNA · v4",
  ftdna_v2y: "FTDNA (Y only) · v2y",
  ftdna_v3y: "FTDNA (Y only) · v3y",
  ftdna_v4y: "FTDNA (Y only) · v4y",
  ldna_v1: "Living DNA · v1",
  ldna_v2: "Living DNA · v2",
  myheritage_v1: "MyHeritage · v1",
  myheritage_v2: "MyHeritage · v2",
  myheritage_v3: "MyHeritage · v3",
  tellmegen: "tellmeGen · v1",
  genera: "Genera · v1",
  mthfr: "MTHFR Genetics · v1",
  meudna_v1: "meuDNA · v1",
  meudna_v2: "meuDNA · v2",
  selfdecode: "SelfDecode · v1",
  nucleus: "Nucleus Genomics · v1",
  aadr_ho: "AADR · HOv1",
  aadr_1240k: "AADR · 1240K",
  aadr_2m: "AADR · 2M",
});

const MICROARRAY_FORMAT_ORDER = Object.keys(MICROARRAY_FORMAT_LABELS);
const MICROARRAY_FORMAT_ALIASES = Object.freeze({
  combined_all: "all",
  combined_v5: "all",
  combinedkit_v5: "all",
  ancestry_v2: "ancestry_v2ab",
  "aadr_1240k+ho": "aadr_1240k",
  aadr_1240k_ho: "aadr_1240k",
});

/** Normalizes microarray format IDs (string or array) to canonical UI order. */
export function normalizeMicroarrayFormats(rawFormats) {
  const list = Array.isArray(rawFormats) ? rawFormats : typeof rawFormats === "string" ? rawFormats.split(",") : [];
  const known = new Set();
  const extras = [];
  for (const item of list) {
    const trimmed = String(item ?? "").trim();
    if (!trimmed) continue;
    const norm = trimmed.toLowerCase().replaceAll("-", "_");
    const canonical = MICROARRAY_FORMAT_ALIASES[norm] ?? norm;
    if (Object.prototype.hasOwnProperty.call(MICROARRAY_FORMAT_LABELS, canonical)) {
      known.add(canonical);
    } else if (!extras.includes(trimmed)) {
      extras.push(trimmed);
    }
  }
  const ordered = MICROARRAY_FORMAT_ORDER.filter((id) => known.has(id));
  return [...ordered, ...extras];
}

/**
 * Finds the first parameter declared in `declaredParams` that is missing from `payload` or has a
 * different value. Returns null when all match; `message` names the values, so it is used only for
 * the operation submissions the runner has always reported that way.
 */
function findPayloadMismatch(
  op,
  declaredParams,
  payload,
  { resolvedInputs = { values: {}, options: {} }, workspace = "/workspace", outDir = "/workspace/out" } = {}
) {
  const entries = Object.entries(declaredParams ?? {});
  if (entries.length === 0) return null;
  if (!payload || typeof payload !== "object") {
    return { key: null, missing: true, message: `No submitted request payload captured for operation "${op}"` };
  }
  for (const [key, rawExpected] of entries) {
    const expected = substituteTemplates(rawExpected, resolvedInputs, workspace, outDir);
    if (!Object.prototype.hasOwnProperty.call(payload, key)) {
      return {
        key,
        missing: true,
        message: `Submitted payload for "${op}" is missing declared parameter "${key}" (expected ${JSON.stringify(expected)}, payload keys: ${Object.keys(payload).join(", ") || "none"})`,
      };
    }
    const actual = payload[key];
    const mismatch = (message) => ({ key, missing: false, message });
    if (op === "microarray/make" && key === "formats") {
      const expectedFormats = normalizeMicroarrayFormats(expected).join(",");
      const actualFormats = normalizeMicroarrayFormats(actual).join(",");
      if (actualFormats !== expectedFormats) {
        return mismatch(
          `Submitted payload mismatch for "${op}" parameter "formats": expected "${expectedFormats}", got "${actualFormats}"`
        );
      }
      continue;
    }
    const valueMismatch = () =>
      mismatch(
        `Submitted payload mismatch for "${op}" parameter "${key}": expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`
      );
    if (typeof expected === "number") {
      if (!(typeof actual === "number" || (typeof actual === "string" && actual.trim())) || Number(actual) !== expected)
        return valueMismatch();
      continue;
    }
    if (Array.isArray(expected)) {
      const actualList = Array.isArray(actual)
        ? actual
        : typeof actual === "string"
          ? actual
              .split(/[\n,]/)
              .map((item) => item.trim())
              .filter(Boolean)
          : null;
      if (
        !actualList ||
        actualList.length !== expected.length ||
        actualList.some((item, index) => !isDeepStrictEqual(item, expected[index]))
      ) {
        return valueMismatch();
      }
      continue;
    }
    if (!isDeepStrictEqual(actual, expected)) return valueMismatch();
  }
  return null;
}

/**
 * Verifies that every parameter declared in `step.params` is present with a
 * matching value in the actual submitted `/v1/ops/<op>` request payload.
 */
export function assertSubmittedPayloadMatches(op, declaredParams, submittedPayload, options = {}) {
  const mismatch = findPayloadMismatch(op, declaredParams, submittedPayload, options);
  if (mismatch) throw new Error(mismatch.message);
}

/** Names a mismatching request field without repeating request values, which may be private. */
function describeFieldMismatch(mismatch) {
  if (mismatch.key === null) return "no request body";
  return mismatch.missing ? `field "${mismatch.key}" is missing` : `field "${mismatch.key}" differs`;
}

function createFixtureLibrary(workspace) {
  const miniDir = `${workspace}/mygenomes/wgsextract-benchmark-hg19-mini`;
  return {
    version: "plan-mock-1",
    people: [
      {
        id: "1111111111111111111111111111111111111111111111111111111111111111",
        name: "HG00096 Fixture",
        files: [
          {
            id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            name: "HG00096.hg19-mini.bam",
            path: `${miniDir}/HG00096.hg19-mini.bam`,
            location: `${miniDir}/HG00096.hg19-mini.bam`,
            tag: "BAM",
            kind: "BAM",
            build: "GRCh37",
            ref: "hg19",
            size_gb: 0.05,
            status: "ready",
            readiness: { coordinate_sorted: true, index: "present", catalog_reference: "installed" },
          },
          {
            id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            name: "HG00096.hg19-mini.cram",
            path: `${miniDir}/HG00096.hg19-mini.cram`,
            location: `${miniDir}/HG00096.hg19-mini.cram`,
            tag: "CRAM",
            kind: "CRAM",
            build: "GRCh37",
            ref: "hg19",
            size_gb: 0.03,
            status: "ready",
            readiness: { coordinate_sorted: true, index: "present", catalog_reference: "installed" },
          },
          {
            id: "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            name: "HG00096.hg19-mini.vcf.gz",
            path: `${miniDir}/HG00096.hg19-mini.vcf.gz`,
            location: `${miniDir}/HG00096.hg19-mini.vcf.gz`,
            tag: "VCF",
            kind: "VCF",
            build: "GRCh37",
            ref: "hg19",
            size_gb: 0.01,
            status: "ready",
            readiness: { coordinate_sorted: true, index: "present", catalog_reference: "installed" },
          },
          {
            id: "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
            name: "HG00096.hg19-mini_R1.fastq.gz",
            path: `${miniDir}/HG00096.hg19-mini_R1.fastq.gz`,
            location: `${miniDir}/HG00096.hg19-mini_R1.fastq.gz`,
            tag: "FASTQ",
            kind: "FASTQ",
            size_gb: 0.02,
            status: "ready",
          },
        ],
      },
    ],
    unassigned: [],
    unlisted: [],
  };
}

function createFixtureTools() {
  return {
    status: "ok",
    cliVersion: "0.16.0-fixture",
    tools: [
      { name: "samtools", group: "mandatory", status: "installed", version: "1.25" },
      { name: "bcftools", group: "mandatory", status: "installed", version: "1.25" },
      { name: "htslib", group: "mandatory", status: "installed", version: "1.25" },
      { name: "bwa-mem2", group: "mandatory", status: "installed", version: "2.2.1" },
      { name: "fastqc", group: "optional", status: "installed", version: "0.12.1" },
      { name: "fastp", group: "optional", status: "installed", version: "0.24.0" },
      { name: "multiqc", group: "optional", status: "installed", version: "1.27" },
      { name: "haplogrep", group: "optional", status: "installed", version: "3.2.1" },
    ],
  };
}

/**
 * Installs offline-safe mock desktop fixtures and API observers on a Playwright page.
 * Blocks all non-loopback requests and records observed `#2181` operations.
 */
export async function attachMockDesktopBridge(page, { baseUrl, allowNetwork, workspace, log }) {
  const baseOrigin = new URL(baseUrl).origin;
  let externalRequestsBlocked = 0;
  let jobCounter = 0;
  const observedOps = new Map();
  const requestLog = createRequestLog();
  const mockJobs = [];
  const stepJobIds = new Set();
  const pendingTimers = new Set();
  const pendingJobEvents = new Set();
  const notifyJobEvents = () => {
    for (const resolve of pendingJobEvents) resolve();
    pendingJobEvents.clear();
  };
  let mockStepGeneration = 0;

  const recordOp = createOpStatusRecorder(observedOps);

  page.once("close", () => {
    for (const timer of pendingTimers) clearTimeout(timer);
    pendingTimers.clear();
    notifyJobEvents();
  });

  const state = {
    testGenomeInstalled: false,
    installedGenomes: new Set(),
    aadrInstalled: false,
  };

  const buildReferencesInventory = () => {
    const catalog = [
      { code: "hg19", file: "hg19.fa.gz", build: "hg19", source: "UCSC", size_bytes: 0 },
      { code: "hs38DH", file: "hs38DH.fa.gz", build: "hg38", source: "NIH-Alt", size_bytes: 0 },
    ].map((item) => ({
      ...item,
      status: state.installedGenomes.has(item.code) ? "installed" : "missing",
    }));
    const localGenomes = [...state.installedGenomes].map((code) => ({
      name: `${code}.fa.gz`,
      configured: code === "hg19",
      faiIndex: true,
      gziIndex: true,
      dictionary: true,
      bwaIndex: true,
      bwaMem2Index: true,
      bwaMem3Index: false,
    }));
    return {
      status: {
        referenceLibrary: { path: `${workspace}/reference`, exists: true },
        referenceGenomeLibrary: { available: true, exists: true, path: `${workspace}/reference/genomes` },
        genomes: localGenomes,
        annotations: {},
        managedResources: {
          hg19: { "microarray-targets": state.aadrInstalled ? "installed" : "missing" },
          hg38: { "microarray-targets": state.aadrInstalled ? "installed" : "missing" },
          shared: { aadr: state.aadrInstalled ? "installed" : "missing" },
        },
        bootstrap: { installed: true, installedVersion: "1.0" },
        vepCache: { versions: [] },
      },
      listing: { genomes: catalog },
      removalAllowed: false,
      resourceRemovalAllowed: false,
      downloadsAvailable: true,
      folders: { state: "ready", canCreate: true, missing: [] },
    };
  };

  const refreshMockOpStatus = (op) => {
    const statuses = mockJobs.filter((job) => stepJobIds.has(job.id) && job.op === op).map((job) => job.status);
    const failure = statuses.find((status) => TERMINAL_JOB_STATUSES.has(status) && status !== "succeeded");
    const leastAdvanced = statuses.reduce((least, status) =>
      OP_STATUS_RANK[status] < OP_STATUS_RANK[least] ? status : least
    );
    observedOps.set(op, failure ?? leastAdvanced);
  };

  const pushJob = (op, params = {}, explicitId = null) => {
    const id = explicitId || `plan-job-${++jobCounter}`;
    const now = new Date().toISOString();
    const job = {
      id,
      op,
      status: "running",
      created: now,
      started: now,
      finished: null,
      params,
      result: null,
    };
    mockJobs.unshift(job);
    stepJobIds.add(id);
    const generation = mockStepGeneration;
    refreshMockOpStatus(op);
    // Transition mock job cleanly from submitted/running to terminal "succeeded".
    const timer = setTimeout(() => {
      pendingTimers.delete(timer);
      job.status = "succeeded";
      if (op === "library/examples/get" && params.id === "test-genome") {
        state.testGenomeInstalled = true;
      } else if (op === "data/get" && (params.id === "aadr" || params.id === "microarray-targets")) {
        state.aadrInstalled = true;
      } else if (op === "ref/get" && typeof params.id === "string") {
        state.installedGenomes.add(params.id);
      }
      job.finished = new Date().toISOString();
      job.result = { status: "succeeded", metrics: {}, outputs: [] };
      if (generation === mockStepGeneration) {
        refreshMockOpStatus(op);
      }
      notifyJobEvents();
    }, 25);
    timer.unref?.();
    pendingTimers.add(timer);
    return id;
  };

  // Playwright fulfills a finite SSE response. Hold it until a pending job finishes,
  // then replay all statuses so the UI refreshes inventory through its real job store.
  const fulfillGlobalJobEvents = async (route) => {
    if (mockJobs.length === 0 || mockJobs.some((job) => !TERMINAL_JOB_STATUSES.has(job.status))) {
      await new Promise((resolve) => pendingJobEvents.add(resolve));
    }
    if (page.isClosed()) return;
    const body = mockJobs
      .map((job) => `event: status\ndata: ${JSON.stringify({ job_id: job.id, status: job.status })}\n\n`)
      .join("");
    return route.fulfill({ contentType: "text/event-stream", body });
  };

  await page.addInitScript(
    ([healthKey, healthVersion]) => {
      globalThis.__GFC_API_TOKEN__ = "next-test-plan-mock";
      globalThis.localStorage.setItem(healthKey, healthVersion);
    },
    [HEALTH_ACKNOWLEDGED_KEY, HEALTH_CONSENT_VERSION]
  );

  // Hard offline barrier: abort every request leaving the local loopback server.
  await page.route(
    (url) => url.origin !== baseOrigin,
    (route) => {
      externalRequestsBlocked += 1;
      log(`Blocked external request: ${route.request().url()}`);
      return route.abort();
    }
  );

  await page.route(`${baseOrigin}/api/next/settings`, (route) =>
    route.fulfill({
      json: {
        ui: "next",
        appVersion: "0.16.0-fixture",
        setupRevision: 4,
        workspace,
        bundleWorkspace: `${workspace}/app`,
        path: `${workspace}/config.toml`,
        target: `${workspace}/config.toml`,
        network: {
          consent: "accepted",
          mode: allowNetwork ? "full" : "off",
          detectedCost: "unconstrained",
          allowUpdateChecks: false,
        },
        values: {
          output_directory: `${workspace}/output`,
          temp_directory: `${workspace}/tmp`,
          keep_awake: false,
        },
      },
    })
  );

  await page.route(`${baseOrigin}/api/manifest`, (route) =>
    route.fulfill({ json: { bundleState: { uiMode: "next" }, networkSettings: { consent: "accepted", mode: "off" } } })
  );
  await page.route(`${baseOrigin}/api/state/save`, (route) => route.fulfill({ json: { ok: true } }));
  await page.route(`${baseOrigin}/api/next/tools`, (route) => {
    recordOp("tools/list", "ok");
    return route.fulfill({ json: createFixtureTools() });
  });
  await page.route(`${baseOrigin}/api/next/setup/**`, (route) =>
    route.fulfill({ json: { status: "ready", steps: [], runtimeReady: true } })
  );
  await page.route(`${baseOrigin}/api/next/library**`, (route) =>
    route.fulfill({ json: createFixtureLibrary(workspace) })
  );
  await page.route(`${baseOrigin}/api/next/references`, (route) => {
    recordOp("ref/status", "ok");
    return route.fulfill({ json: buildReferencesInventory() });
  });
  await page.route(`${baseOrigin}/api/next/references/examples`, (route) =>
    route.fulfill({
      json: {
        testGenome: {
          status: state.testGenomeInstalled ? "installed" : "missing",
          path: `${workspace}/mygenomes/wgsextract-benchmark-hg19-mini`,
        },
        downloadsAvailable: true,
        examples: [
          {
            id: "hg19-mini",
            label: "HG00096 hg19 mini benchmark",
            type: "BAM",
            size: "50 MB",
            files: 5,
            tags: ["benchmark", "hg19"],
          },
        ],
      },
    })
  );
  await page.route(`${baseOrigin}/api/next/references/download`, (route) => {
    const payload = route.request().postDataJSON() ?? {};
    const targetId = String(payload.id ?? "resource");
    const record = requestLog.add({
      sequence: requestLog.nextSequence(),
      kind: "reference",
      path: "/api/next/references/download",
      payload,
    });
    if (!payload.approval) {
      return route.fulfill({
        json: {
          consent: {
            mode: "full",
            approval: `fixture-approval-${targetId}`,
            origins: ["https://fixtures.invalid"],
            files: [`${targetId}.fixture`],
            folders: [`${workspace}/reference`],
            downloadBytes: 1_000_000,
          },
        },
      });
    }
    const op = referenceDownloadOp(payload);
    recordOp(op, "submitted");
    const id = pushJob(op, payload);
    record.jobId = id;
    return route.fulfill({ json: { job: { id } } });
  });
  await page.route(`${baseOrigin}/api/next/references/check`, (route) => {
    const payload = route.request().postDataJSON() ?? {};
    const sequence = requestLog.nextSequence();
    recordOp("ref/check", "submitted");
    const id = pushJob("ref/check", payload);
    requestLog.add({ sequence, kind: "reference", path: "/api/next/references/check", payload, jobId: id });
    return route.fulfill({ json: { job: { id } } });
  });
  await page.route(`${baseOrigin}/api/next/references/resource`, (route) =>
    route.fulfill({ json: { checked: { status: "installed" } } })
  );
  await page.route(`${baseOrigin}/api/next/jobs`, (route) => route.fulfill({ json: { jobs: mockJobs } }));
  await page.route(`${baseOrigin}/api/next/jobs?*`, (route) => route.fulfill({ json: { jobs: mockJobs } }));
  await page.route(`${baseOrigin}/api/next/jobs/*/events`, (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const match = /\/api\/next\/jobs\/([^/]+)\/events$/.exec(pathname);
    const job = mockJobs.find((item) => item.id === match?.[1]);
    const status = job?.status ?? "succeeded";
    const body = TERMINAL_JOB_STATUSES.has(status)
      ? `event: done\ndata: ${JSON.stringify({ status })}\n\n`
      : `event: status\ndata: ${JSON.stringify({ status })}\n\n`;
    return route.fulfill({ contentType: "text/event-stream", body });
  });
  await page.route(`${baseOrigin}/api/next/jobs/*`, (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const match = /\/api\/next\/jobs\/([^/]+)/.exec(pathname);
    const job = mockJobs.find((item) => item.id === match?.[1]);
    if (!job) return route.fulfill({ status: 404, json: { error: "Job not found." } });
    return route.fulfill({ json: job });
  });
  await page.route(`${baseOrigin}/api/next/jobs/events`, fulfillGlobalJobEvents);

  // Forward /v1/* to the local mock preview server without x-gfc-token, observing all #2181 ops.
  await page.route(`${baseOrigin}/v1/**`, async (route) => {
    const request = route.request();
    const parsed = new URL(request.url());
    const headers = { ...request.headers() };
    delete headers["x-gfc-token"];

    if (parsed.pathname === "/v1/library") {
      return route.fulfill({ json: createFixtureLibrary(workspace) });
    }
    if (parsed.pathname === "/v1/jobs" && request.method() === "GET") {
      return route.fulfill({ json: { jobs: mockJobs } });
    }
    if (parsed.pathname === "/v1/jobs/events" && request.method() === "GET") {
      return fulfillGlobalJobEvents(route);
    }
    if (parsed.pathname.startsWith("/v1/jobs/") && request.method() === "GET") {
      const eventsMatch = /^\/v1\/jobs\/([^/]+)\/events$/.exec(parsed.pathname);
      if (eventsMatch) {
        const jobId = decodeURIComponent(eventsMatch[1]);
        const job = mockJobs.find((item) => item.id === jobId);
        if (job) {
          const body = TERMINAL_JOB_STATUSES.has(job.status)
            ? `event: done\ndata: ${JSON.stringify({ status: job.status })}\n\n`
            : `event: status\ndata: ${JSON.stringify({ status: job.status })}\n\n`;
          return route.fulfill({ contentType: "text/event-stream", body });
        }
      }
      const jobMatch = /^\/v1\/jobs\/([^/]+)$/.exec(parsed.pathname);
      if (jobMatch) {
        const jobId = decodeURIComponent(jobMatch[1]);
        const job = mockJobs.find((item) => item.id === jobId);
        if (job) {
          return route.fulfill({ json: job });
        }
      }
    }
    if (parsed.pathname === "/v1/estimate" && request.method() === "POST") {
      const body = request.postDataJSON();
      requestLog.add({
        sequence: requestLog.nextSequence(),
        kind: "estimate",
        path: parsed.pathname,
        op: typeof body?.op === "string" ? body.op : null,
        payload: body?.params ?? {},
      });
      if (typeof body?.op === "string") recordOp(body.op, "ok");
      return route.fulfill({
        json: {
          ready: true,
          diagnostics: [],
          steps: [`Run ${body?.op ?? "operation"}`],
          output_bytes: 1_000_000,
          temp_bytes: 250_000,
          memory_bytes: 512_000_000,
          download_bytes: 0,
          uncertainty: ["Offline fixture estimate."],
        },
      });
    }
    if (parsed.pathname.startsWith("/v1/ops/")) {
      const opName = decodeURIComponent(parsed.pathname.slice("/v1/ops/".length));
      if (request.method() === "GET") {
        recordOp(opName, "ok");
        const upstream = await route.fetch({ headers });
        if (upstream.ok()) {
          if (opName === "reads/unindex") {
            const schema = await upstream.json();
            return route.fulfill({ response: upstream, json: { ...schema, destructive: true } });
          }
          return route.fulfill({ response: upstream });
        }
        return route.fulfill({
          json: {
            certification: "Tested",
            command: "fixture",
            op: opName,
            kind: "job",
            summary: `Fixture operation ${opName}`,
            params: {
              type: "object",
              required: ["input"],
              properties: {
                input: { type: "string", format: "path", "x-ui-label": "Input file", "x-ui-group": "essentials" },
                ref: { type: "string", format: "path", "x-ui-label": "Reference", "x-ui-group": "essentials" },
                outdir: { type: "string", format: "path", "x-ui-label": "Output folder", "x-ui-group": "resources" },
              },
            },
          },
        });
      }
      if (request.method() === "POST") {
        const params = request.postDataJSON() ?? {};
        const sequence = requestLog.nextSequence();
        const explicitId = request.headers()["x-wgse-job-id"] || null;
        const id = pushJob(opName, params, explicitId);
        requestLog.add({ sequence, kind: "operation", path: parsed.pathname, op: opName, payload: params, jobId: id });
        return route.fulfill({ json: { id, op: opName, status: "running" } });
      }
    }
    return route.continue({ headers });
  });

  return {
    getExternalRequestsBlocked: () => externalRequestsBlocked,
    getObservedOps: () => new Map(observedOps),
    getLastSubmittedJobId: (op) => mockJobs.find((job) => job.op === op)?.id ?? null,
    getJobStatus: (jobId) => mockJobs.find((job) => job.id === jobId)?.status,
    getRequestBoundary: requestLog.boundary,
    getRequestsSince: requestLog.since,
    clearStepOps: () => {
      mockStepGeneration += 1;
      stepJobIds.clear();
      observedOps.clear();
      requestLog.clear();
    },
  };
}

/** Attaches read-only API observers for `--real` mode without intercepting or mocking responses. */
export function attachRealApiObserver(page, { baseUrl }) {
  const baseOrigin = new URL(baseUrl).origin;
  const observedOps = new Map();
  const requestLog = createRequestLog();
  // Sequence, step generation and request-log record captured at request start. A response
  // without a seen request start is numbered and recorded on arrival, in the current generation.
  const requestStarts = new WeakMap();
  // One entry per job-starting response this step, so same-op siblings (for example the two
  // `ref/check` jobs in `verify-hg19`) are each tracked; `jobId` stays null for ID-less responses.
  const stepSubmissions = [];
  // Retain request-start sequence across steps: responses and bodies can resolve out of order.
  const runSubmissions = [];
  const stepJobIdToOp = new Map();
  // Latest status of every job ID seen this step, bound or not, so list or detail bodies that
  // resolve before the submission's own body still count once that job ID binds.
  const stepJobStatusById = new Map();
  const runJobStatusById = new Map();
  let stepGeneration = 0;
  const recordOp = createOpStatusRecorder(observedOps);

  const opJobIds = (op) =>
    stepSubmissions.filter((submission) => submission.op === op && submission.jobId).map((s) => s.jobId);

  // An op reports its least-advanced submission, so `succeeded` needs every sibling bound and
  // succeeded; any terminal non-success reports first. ID-less submissions stay `submitted`.
  const refreshOpStatus = (op) => {
    const statuses = stepSubmissions
      .filter((submission) => submission.op === op)
      .map((submission) => (submission.jobId ? (stepJobStatusById.get(submission.jobId) ?? "submitted") : "submitted"));
    if (statuses.length === 0) return;
    const failure = statuses.find((status) => TERMINAL_JOB_STATUSES.has(status) && status !== "succeeded");
    const leastAdvanced = statuses.reduce((least, status) =>
      OP_STATUS_RANK[status] < OP_STATUS_RANK[least] ? status : least
    );
    observedOps.set(op, failure ?? leastAdvanced);
  };

  const recordJobStatus = (jobId, status) => {
    if (typeof status !== "string" || (status !== "running" && !TERMINAL_JOB_STATUSES.has(status))) return;
    const recorded = runJobStatusById.get(jobId);
    if (!recorded || !TERMINAL_JOB_STATUSES.has(recorded)) runJobStatusById.set(jobId, status);
    const existing = stepJobStatusById.get(jobId);
    if (existing && TERMINAL_JOB_STATUSES.has(existing)) return;
    stepJobStatusById.set(jobId, status);
    const op = stepJobIdToOp.get(jobId);
    if (op) refreshOpStatus(op);
  };

  const bindSubmission = (submission, jobId) => {
    const replacedId = submission.jobId;
    submission.jobId = jobId;
    if (replacedId && replacedId !== jobId && !stepSubmissions.some((other) => other.jobId === replacedId)) {
      stepJobIdToOp.delete(replacedId);
    }
    stepJobIdToOp.set(jobId, submission.op);
  };

  const addSubmission = (op, sequence) => {
    const submission = { op, sequence, jobId: null };
    stepSubmissions.push(submission);
    runSubmissions.push(submission);
    return submission;
  };

  const trackJobResponse = (op, response, generation, sequence) => {
    const submission = addSubmission(op, sequence);
    const explicitId = response.request().headers?.()["x-wgse-job-id"];
    if (typeof explicitId === "string" && explicitId) bindSubmission(submission, explicitId);
    refreshOpStatus(op);
    void response
      .json()
      .then((body) => {
        if (generation !== stepGeneration) return;
        const jobId = body?.id ?? body?.job?.id;
        if (typeof jobId === "string" && jobId) bindSubmission(submission, jobId);
        // A terminal status in the POST body counts only for the job ID it was correlated to.
        const status = body?.status ?? body?.job?.status;
        if (submission.jobId && typeof status === "string" && TERMINAL_JOB_STATUSES.has(status)) {
          recordJobStatus(submission.jobId, status);
        }
        refreshOpStatus(op);
      })
      .catch(() => undefined);
  };

  // Reference downloads answer 200 without a job for fresh or blocked consent, `installed`, and
  // `uncertain`; only a returned `job.id` is a submission.
  const trackReferenceDownloadResponse = (op, response, generation, sequence) => {
    void response
      .json()
      .then((body) => {
        if (generation !== stepGeneration) return;
        const jobId = body?.job?.id;
        if (typeof jobId !== "string" || !jobId) return;
        bindSubmission(addSubmission(op, sequence), jobId);
        refreshOpStatus(op);
      })
      .catch(() => undefined);
  };

  // Settles a reference record with its job ID once the response body resolves.
  const settleReferenceRecord = (record, response, generation) => {
    void response
      .json()
      .then((body) => {
        if (generation !== stepGeneration) return;
        const jobId = body?.job?.id;
        if (typeof jobId === "string" && jobId) record.jobId = jobId;
      })
      .catch(() => undefined)
      .finally(() => {
        record.settled = true;
      });
  };

  const failRequestRecord = (record) => {
    if (!record) return;
    record.failed = true;
    record.settled = true;
  };

  page.on("request", (request) => {
    const start = { sequence: requestLog.nextSequence(), generation: stepGeneration, record: null };
    requestStarts.set(request, start);
    const parsed = new URL(request.url());
    if (parsed.origin !== baseOrigin || request.method() !== "POST") return;
    const fields = requestRecordFields(parsed.pathname, request);
    if (fields) start.record = requestLog.add({ ...fields, sequence: start.sequence, settled: false });
  });

  page.on("requestfailed", (request) => {
    failRequestRecord(requestStarts.get(request)?.record);
  });

  page.on("response", (response) => {
    const parsed = new URL(response.url());
    if (parsed.origin !== baseOrigin) return;
    const request = response.request();
    const start = requestStarts.get(request);
    const generation = start?.generation ?? stepGeneration;
    // A request the previous step started belongs to that step, however late it answers.
    if (generation !== stepGeneration) return;
    let record = start?.record ?? null;
    if (!response.ok()) {
      failRequestRecord(record);
      return;
    }
    const method = request.method();
    if (!record && method === "POST") {
      const fields = requestRecordFields(parsed.pathname, request);
      if (fields) {
        record = requestLog.add({ ...fields, sequence: start?.sequence ?? requestLog.nextSequence(), settled: false });
      }
    }
    const sequence = start?.sequence ?? record?.sequence ?? requestLog.nextSequence();
    if (record && record.kind !== "reference") record.settled = true;
    if (parsed.pathname.startsWith("/v1/ops/")) {
      const op = decodeURIComponent(parsed.pathname.slice("/v1/ops/".length));
      if (method === "POST") {
        trackJobResponse(op, response, generation, sequence);
      } else {
        recordOp(op, "ok");
      }
    } else if (parsed.pathname === "/api/next/references/download" && record) {
      settleReferenceRecord(record, response, generation);
      if (record.payload.approval) {
        trackReferenceDownloadResponse(referenceDownloadOp(record.payload), response, generation, sequence);
      }
    } else if (parsed.pathname === "/api/next/references/check" && record) {
      settleReferenceRecord(record, response, generation);
      trackJobResponse("ref/check", response, generation, sequence);
    } else if (
      method === "GET" &&
      (JOB_DETAIL_PATH.test(parsed.pathname) || parsed.pathname === "/v1/jobs" || parsed.pathname === "/api/next/jobs")
    ) {
      const singleJobMatch = JOB_DETAIL_PATH.exec(parsed.pathname);
      const urlJobId = singleJobMatch ? decodeURIComponent(singleJobMatch[1]) : null;
      void response
        .json()
        .then((body) => {
          if (generation !== stepGeneration) return;
          const jobs = Array.isArray(body?.jobs) ? body.jobs : body && typeof body === "object" ? [body] : [];
          for (const job of jobs) {
            if (!job || typeof job !== "object") continue;
            const jobId = typeof job.id === "string" && job.id ? job.id : jobs.length === 1 ? urlJobId : null;
            if (!jobId) continue;
            recordJobStatus(jobId, job.status);
          }
        })
        .catch(() => undefined);
    } else if (parsed.pathname === "/api/next/tools") {
      recordOp("tools/list", "ok");
    } else if (parsed.pathname === "/api/next/references") {
      recordOp("ref/status", "ok");
    }
  });

  return {
    getExternalRequestsBlocked: () => 0,
    getObservedOps: () => new Map(observedOps),
    getLastSubmittedJobId(op) {
      let latest = null;
      for (const submission of runSubmissions) {
        if (submission.op === op && (!latest || submission.sequence > latest.sequence)) latest = submission;
      }
      return latest?.jobId ?? null;
    },
    getRequestBoundary: requestLog.boundary,
    getRequestsSince: requestLog.since,
    getJobStatus: (jobId) => runJobStatusById.get(jobId),
    async pollJobStatus(jobId, { deadline }) {
      for (const endpoint of [
        `${baseOrigin}/v1/jobs/${encodeURIComponent(jobId)}`,
        `${baseOrigin}/api/next/jobs/${encodeURIComponent(jobId)}`,
      ]) {
        const timeout = deadline - Date.now();
        if (timeout <= 0) return;
        const res = await page.request.get(endpoint, { timeout }).catch(() => null);
        if (!res?.ok()) continue;
        const job = await res.json().catch(() => null);
        if (job && (!job.id || job.id === jobId)) recordJobStatus(jobId, job.status);
        return;
      }
    },
    async pollOpStatus(op, { deadline } = {}) {
      const generation = stepGeneration;
      for (const jobId of opJobIds(op)) {
        const current = stepJobStatusById.get(jobId);
        if (current && TERMINAL_JOB_STATUSES.has(current)) continue;
        for (const endpoint of [
          `${baseOrigin}/v1/jobs/${encodeURIComponent(jobId)}`,
          `${baseOrigin}/api/next/jobs/${encodeURIComponent(jobId)}`,
        ]) {
          const timeout = deadline === undefined ? undefined : deadline - Date.now();
          if (timeout !== undefined && timeout <= 0) return;
          const res = await page.request.get(endpoint, { timeout }).catch(() => null);
          if (generation !== stepGeneration) return;
          if (!res || !res.ok()) continue;
          const job = await res.json().catch(() => null);
          if (generation !== stepGeneration) return;
          if (stepJobIdToOp.get(jobId) !== op) break;
          const returnedId = typeof job?.id === "string" && job.id ? job.id : jobId;
          if (returnedId === jobId && job && typeof job.status === "string" && TERMINAL_JOB_STATUSES.has(job.status)) {
            recordJobStatus(jobId, job.status);
          }
          break;
        }
      }
    },
    clearStepOps: () => {
      stepGeneration += 1;
      observedOps.clear();
      requestLog.clear();
      stepSubmissions.length = 0;
      stepJobIdToOp.clear();
      stepJobStatusById.clear();
    },
  };
}

function locateTarget(page, { role, name, label, text, exact }) {
  if (label) return page.getByLabel(label, { exact });
  if (role) return page.getByRole(role, name !== undefined ? { name, exact } : undefined);
  return page.getByText(text, { exact });
}

async function selectSegmentedValue(groupLocator, value, timeoutMs) {
  await groupLocator.waitFor({ state: "visible", timeout: timeoutMs });
  const radio = groupLocator.locator(`input[type="radio"][value=${JSON.stringify(String(value))}]`).first();
  await radio.waitFor({ state: "attached", timeout: timeoutMs });
  if (!(await radio.isChecked())) {
    const label = radio.locator("xpath=ancestor::label[1]");
    if ((await label.count()) > 0) {
      await label.click({ timeout: timeoutMs });
    } else {
      await radio.check({ force: true, timeout: timeoutMs });
    }
  }
}

async function ensureAllOptionsOpen(page, timeoutMs) {
  const details = page.locator("details.task-options").first();
  await details.waitFor({ state: "visible", timeout: timeoutMs });
  const isOpen = await details.evaluate((el) => el.open);
  if (!isOpen) {
    await details.locator("> summary").first().click({ timeout: timeoutMs });
    await page.locator("details.task-options[open]").first().waitFor({ state: "visible", timeout: timeoutMs });
  }
}

async function openEnclosingDisclosures(page, controlLocator, timeoutMs) {
  const closedSummaries = controlLocator.locator("xpath=ancestor::details[not(@open)]/summary[1]");
  const count = await closedSummaries.count();
  for (let i = count - 1; i >= 0; i--) {
    await closedSummaries.nth(i).click({ timeout: timeoutMs });
  }
}

async function applyControlValue(control, value, timeoutMs) {
  const tag = await control.evaluate((el) => el.tagName);
  const inputType = await control.getAttribute("type");
  const role = await control.getAttribute("role");

  if (tag === "SELECT") {
    const optionValue = typeof value === "boolean" ? String(value) : String(value);
    await control.selectOption(optionValue, { timeout: timeoutMs });
    return;
  }
  if (inputType === "checkbox" && typeof value === "boolean") {
    if (value) await control.check({ timeout: timeoutMs });
    else await control.uncheck({ timeout: timeoutMs });
    return;
  }
  if (role === "group" && (await control.locator('input[type="radio"]').count()) > 0) {
    await selectSegmentedValue(control, String(value), timeoutMs);
    return;
  }
  if (Array.isArray(value)) {
    await control.fill(value.map(String).join("\n"), { timeout: timeoutMs });
    return;
  }
  if (typeof value === "string" || typeof value === "number") {
    await control.fill(String(value), { timeout: timeoutMs });
    return;
  }
  throw new Error(`Unsupported control value for <${tag.toLowerCase()}>: ${JSON.stringify(value)}`);
}

async function applyMicroarrayGuidedParams(page, step, { resolvedInputs, workspace, outDir, timeoutMs, log }) {
  const editableParams = Object.fromEntries(
    Object.entries(step.params ?? {}).filter(([key]) => !step.presetParams?.includes(key))
  );
  const resolvedParams = substituteTemplates(editableParams, resolvedInputs, workspace, outDir);
  const entries = Object.entries(resolvedParams);
  if (entries.length === 0) return;

  // 1. Apply source input first (changing input resets sample, reference, and advanced options in DnaTest.svelte).
  if (Object.prototype.hasOwnProperty.call(resolvedParams, "input")) {
    const inputBox = page.getByRole("textbox", { name: "Made from" }).first();
    await inputBox.waitFor({ state: "visible", timeout: timeoutMs });
    await inputBox.fill(String(resolvedParams.input), { timeout: timeoutMs });
    log(`Guided microarray param input = ${resolvedParams.input}`);
  }

  // 2. Apply declared formats cleanly (clear defaults with "Select none", then check each declared format).
  if (Object.prototype.hasOwnProperty.call(resolvedParams, "formats")) {
    const formats = normalizeMicroarrayFormats(resolvedParams.formats);
    if (formats.length === 0) {
      throw new Error(`Step "${step.id}" declared empty microarray formats`);
    }
    const selectNone = page.getByRole("button", { name: "Select none" }).first();
    await selectNone.waitFor({ state: "visible", timeout: timeoutMs });
    await selectNone.click({ timeout: timeoutMs });
    for (const formatId of formats) {
      const label = MICROARRAY_FORMAT_LABELS[formatId];
      if (!label) {
        throw new Error(`Unknown microarray format "${formatId}" in step "${step.id}"`);
      }
      const checkbox = page.getByRole("checkbox", { name: label, exact: true }).first();
      await checkbox.waitFor({ state: "visible", timeout: timeoutMs });
      await checkbox.and(page.locator(":enabled")).waitFor({ timeout: timeoutMs });
      await checkbox.check({ timeout: timeoutMs });
    }
    log(`Guided microarray param formats = ${formats.join(",")}`);
  }

  // 3. Apply curated and schema-driven advanced options inside "All options".
  const remaining = entries.filter(([key]) => key !== "input" && key !== "formats");
  if (remaining.length === 0) return;

  await ensureAllOptionsOpen(page, timeoutMs);

  for (const [key, value] of remaining) {
    switch (key) {
      case "ref": {
        const field = page.getByLabel("Reference FASTA").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await field.fill(String(value), { timeout: timeoutMs });
        log(`Guided microarray param ref = ${value}`);
        break;
      }
      case "sample": {
        const field = page.getByLabel("VCF sample").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await field.fill(String(value), { timeout: timeoutMs });
        log(`Guided microarray param sample = ${value}`);
        break;
      }
      case "aadr_sample_id": {
        const field = page.getByLabel("AADR sample label").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await field.fill(String(value), { timeout: timeoutMs });
        log(`Guided microarray param aadr_sample_id = ${value}`);
        break;
      }
      case "aadr_sex": {
        const group = page.getByRole("group", { name: "AADR metadata sex" }).first();
        await selectSegmentedValue(group, String(value), timeoutMs);
        log(`Guided microarray param aadr_sex = ${value}`);
        break;
      }
      case "strand_ambiguous": {
        const group = page.getByRole("group", { name: "A/T and C/G markers" }).first();
        await selectSegmentedValue(group, String(value), timeoutMs);
        log(`Guided microarray param strand_ambiguous = ${value}`);
        break;
      }
      case "min_gq": {
        const field = page.getByLabel("Minimum genotype quality").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await field.fill(String(value), { timeout: timeoutMs });
        log(`Guided microarray param min_gq = ${value}`);
        break;
      }
      case "min_dp": {
        const field = page.getByLabel("Minimum depth").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await field.fill(String(value), { timeout: timeoutMs });
        log(`Guided microarray param min_dp = ${value}`);
        break;
      }
      case "call_reasons": {
        const field = page.getByLabel("Explain blanks").first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        if (value) await field.check({ timeout: timeoutMs });
        else await field.uncheck({ timeout: timeoutMs });
        log(`Guided microarray param call_reasons = ${value}`);
        break;
      }
      default: {
        // Schema-driven GuidedOptionFields render with id `${prefix}tool-field-${key}` (e.g. outdir, threads).
        const field = page.locator(`[id$="-tool-field-${key}"], #tool-field-${key}`).first();
        await field.waitFor({ state: "visible", timeout: timeoutMs });
        await applyControlValue(field, value, timeoutMs);
        log(`Guided microarray advanced param ${key} = ${JSON.stringify(value)}`);
        break;
      }
    }
  }
}

async function applyStepToolParams(page, step, { resolvedInputs, workspace, outDir, timeoutMs, log }) {
  const resolvedParams = substituteTemplates(step.params ?? {}, resolvedInputs, workspace, outDir);
  for (const [key, value] of Object.entries(resolvedParams)) {
    if (step.presetParams?.includes(key)) continue;
    let field = page.locator(`#tool-field-${key}, [id$="-tool-field-${key}"]`).first();
    if (key === "region" && (await field.count()) === 0) {
      const regionGroup = page.getByRole("group", { name: "Region" }).first();
      if ((await regionGroup.count()) > 0) {
        await selectSegmentedValue(regionGroup, "coordinates", timeoutMs);
      }
      field = page.locator(`#tool-field-${key}`).first();
    }
    if ((await field.count()) === 0) {
      // Open any closed advanced disclosure in case the field is lazily mounted.
      const disclosures = await page.locator("details.tool-disclosure, details.task-options").all();
      for (const disclosure of disclosures) {
        if ((await disclosure.getAttribute("open")) === null) {
          await disclosure.locator(":scope > summary").click({ timeout: timeoutMs });
        }
      }
      field = page.locator(`#tool-field-${key}, [id$="-tool-field-${key}"]`).first();
    }
    if ((await field.count()) === 0) {
      throw new Error(`Could not find control for declared parameter "${key}" in step "${step.id}" (op=${step.op})`);
    }
    const visible = await field.isVisible().catch(() => false);
    if (!visible) {
      await openEnclosingDisclosures(page, field, timeoutMs);
      await field.waitFor({ state: "visible", timeout: timeoutMs });
    }
    await applyControlValue(field, value, timeoutMs);
    log(`Param #tool-field-${key} = ${JSON.stringify(value)}`);
  }
}

/**
 * Waits until every matching request sent after `boundary` has settled and at least one of them
 * counts, then returns the counted records. Requests sent before the action fall before the
 * boundary; a matching request still waiting for its response holds the action until the deadline,
 * and failed requests never count.
 */
async function waitForActionRequests(
  page,
  observer,
  boundary,
  { matches, counts, request, description, timeoutMs, signal }
) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (signal?.aborted) throw createAbortError();
    const found = observer.getRequestsSince(boundary).filter(matches);
    const unanswered = found.filter((record) => !record.settled).length;
    const counted = unanswered === 0 ? found.filter((record) => !record.failed && counts(record)) : [];
    if (counted.length > 0) return counted;
    if (Date.now() >= deadline) {
      if (unanswered > 0) {
        throw new Error(
          `${unanswered} ${request} request(s) sent by this action got no response within ${timeoutMs}ms`
        );
      }
      throw new Error(`No ${description} was observed for this action within ${timeoutMs}ms`);
    }
    await page.waitForTimeout(50);
  }
}

/** Checks every job-starting request the action sent to `request.path` against its declared body fields. */
async function verifyActionRequest(page, request, boundary, context) {
  const { observer, resolvedInputs, workspace, outDir, timeoutMs, signal, log, verifiedRequests } = context;
  const records = await waitForActionRequests(page, observer, boundary, {
    matches: (record) => record.kind === "reference" && record.path === request.path,
    counts: (record) => Boolean(record.jobId),
    request: `POST ${request.path}`,
    description: `POST ${request.path} request that started a job`,
    timeoutMs,
    signal,
  });
  for (const record of records) {
    const mismatch = findPayloadMismatch(request.path, request.body, record.payload, {
      resolvedInputs,
      workspace,
      outDir,
    });
    if (mismatch) {
      throw new Error(`POST ${request.path} request does not match this action: ${describeFieldMismatch(mismatch)}`);
    }
    verifiedRequests.add(record.sequence);
  }
  log(
    `Verified ${records.length} POST ${request.path} request(s) match all ${Object.keys(request.body).length} expected fields`
  );
}

/**
 * Fails a step that sent an expected kind of job request which no action verified, such as a late
 * sibling, or one still unanswered when the step ends. Waits, at most `timeoutMs`, only while such
 * a request is unanswered.
 */
async function assertStepJobRequestsVerified(page, step, boundary, context) {
  const { observer, resolvedInputs, workspace, outDir, timeoutMs, signal, verifiedRequests } = context;
  const verifiesSubmissions =
    Boolean(step.op) &&
    Object.keys(step.params ?? {}).length > 0 &&
    step.actions.some((action) => action.type === "submit-task");
  const requestPaths = new Set(step.actions.filter((action) => action.request).map((action) => action.request.path));
  const unverifiedRequests = () =>
    observer.getRequestsSince(boundary).filter((record) => {
      if (verifiedRequests.has(record.sequence) || record.failed) return false;
      if (record.kind === "operation") return verifiesSubmissions && record.op === step.op;
      return record.kind === "reference" && requestPaths.has(record.path) && (!record.settled || Boolean(record.jobId));
    });
  const deadline = Date.now() + timeoutMs;
  let unverified = unverifiedRequests();
  while (unverified.some((record) => !record.settled) && Date.now() < deadline) {
    if (signal?.aborted) throw createAbortError();
    await page.waitForTimeout(50);
    unverified = unverifiedRequests();
  }
  if (unverified.length === 0) return;
  const listed = unverified.map((record) => {
    if (!record.settled) return `POST ${record.path} (no response)`;
    if (record.kind !== "operation") return `POST ${record.path}`;
    const mismatch = findPayloadMismatch(step.op, step.params, record.payload, { resolvedInputs, workspace, outDir });
    return `POST ${record.path} (${mismatch ? describeFieldMismatch(mismatch) : "matches the declared params"})`;
  });
  throw new Error(
    `Step "${step.id}" sent ${unverified.length} job request(s) that no action verified: ${listed.join("; ")}`
  );
}

async function runAction(page, action, context) {
  const { step, observer, resolvedInputs, workspace, outDir, timeoutMs, signal, log, verifiedRequests } = context;
  if (signal?.aborted) throw createAbortError();
  const resolveVal = (value) => substituteTemplates(value, resolvedInputs, workspace, outDir);
  switch (action.type) {
    case "click": {
      const target = locateTarget(page, action).first();
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      const boundary = action.request ? observer.getRequestBoundary() : 0;
      await target.click({ timeout: timeoutMs });
      log(`Action click: ${action.name ?? action.text ?? action.role}`);
      if (action.request) await verifyActionRequest(page, action.request, boundary, context);
      break;
    }
    case "fill": {
      const target = locateTarget(page, action).first();
      const value = resolveVal(action.value);
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      await target.fill(value, { timeout: timeoutMs });
      log(`Action fill: ${action.name ?? action.label} = ${value}`);
      break;
    }
    case "check": {
      const target = locateTarget(page, action).first();
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      await target.check({ timeout: timeoutMs });
      log(`Action check: ${action.name ?? action.label}`);
      break;
    }
    case "uncheck": {
      const target = locateTarget(page, action).first();
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      await target.uncheck({ timeout: timeoutMs });
      log(`Action uncheck: ${action.name ?? action.label}`);
      break;
    }
    case "select": {
      const target = locateTarget(page, action).first();
      const value = resolveVal(action.value);
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      await target.selectOption(value, { timeout: timeoutMs });
      log(`Action select: ${action.name ?? action.label} = ${value}`);
      break;
    }
    case "wait": {
      const target = locateTarget(page, action).first();
      await target.waitFor({ state: action.state ?? "visible", timeout: timeoutMs });
      log(`Action wait(${action.state ?? "visible"}): ${action.name ?? action.text ?? action.role}`);
      break;
    }
    case "review-consent": {
      const trigger = page.getByRole(action.triggerRole ?? "button", { name: action.triggerName }).first();
      await trigger.waitFor({ state: "visible", timeout: timeoutMs });
      const boundary = action.request ? observer.getRequestBoundary() : 0;
      await trigger.click({ timeout: timeoutMs });
      const dialog = action.dialogName
        ? page.getByRole("dialog", { name: action.dialogName })
        : page.getByRole("dialog").first();
      await dialog.waitFor({ state: "visible", timeout: timeoutMs });
      const confirm = dialog.getByRole("button", { name: action.confirmName });
      await confirm.waitFor({ state: "visible", timeout: timeoutMs });
      await confirm.click({ timeout: timeoutMs });
      await dialog.waitFor({ state: "hidden", timeout: timeoutMs });
      log(`Action review-consent: ${action.triggerName} -> ${action.confirmName}`);
      if (action.request) await verifyActionRequest(page, action.request, boundary, context);
      break;
    }
    case "check-inputs": {
      const actionsRegion = page.getByRole("region", { name: "Tool actions" });
      const checkBtn = actionsRegion.getByRole("button", { name: action.buttonName ?? /Check inputs|Recheck/i });
      await checkBtn.waitFor({ state: "visible", timeout: timeoutMs });
      await applyStepToolParams(page, step, { resolvedInputs, workspace, outDir, timeoutMs, log });
      context.toolParamsApplied = true;
      await checkBtn.and(page.locator(":enabled")).waitFor({ timeout: timeoutMs });
      const boundary = observer.getRequestBoundary();
      await checkBtn.click({ timeout: timeoutMs });
      const submitBtn = actionsRegion.locator('button[data-kind="primary"]').first();
      await submitBtn.and(page.locator(":enabled")).waitFor({ timeout: timeoutMs });
      if (step.op && Object.keys(step.params ?? {}).length > 0) {
        // Automatic checks sent while controls were still being filled fall before the boundary.
        const estimates = await waitForActionRequests(page, observer, boundary, {
          matches: (record) => record.kind === "estimate" && record.op === step.op,
          counts: () => true,
          request: "POST /v1/estimate",
          description: `POST /v1/estimate request for ${step.op}`,
          timeoutMs,
          signal,
        });
        for (const record of estimates) {
          const mismatch = findPayloadMismatch(step.op, step.params, record.payload, {
            resolvedInputs,
            workspace,
            outDir,
          });
          if (mismatch) {
            throw new Error(
              `Check inputs request for ${step.op} does not match the declared params: ${describeFieldMismatch(mismatch)}`
            );
          }
        }
        log(
          `Verified check inputs request for ${step.op} matches all ${Object.keys(step.params).length} declared params`
        );
      }
      log("Action check-inputs: preflight ready");
      break;
    }
    case "submit-task": {
      const isGuidedMicroarray = step.op === "microarray/make" && step.route.startsWith("/next/task/microarray");
      let button;
      if (action.buttonName) {
        button = page.getByRole("button", { name: action.buttonName }).first();
      } else {
        const actionsRegion = page.getByRole("region", { name: "Tool actions" });
        button = actionsRegion.locator('button[data-kind="primary"]').first();
      }
      await button.waitFor({ state: "visible", timeout: timeoutMs });
      // Re-filling controls after Check inputs can invalidate its successful preflight.
      if (Object.keys(step.params ?? {}).length > 0 && (isGuidedMicroarray || !context.toolParamsApplied)) {
        const applyParams = isGuidedMicroarray ? applyMicroarrayGuidedParams : applyStepToolParams;
        await applyParams(page, step, { resolvedInputs, workspace, outDir, timeoutMs, log });
        context.toolParamsApplied = true;
      }
      await button.and(page.locator(":enabled")).waitFor({ timeout: timeoutMs });
      const boundary = observer.getRequestBoundary();
      await button.click({ timeout: timeoutMs });
      if (action.dialogName && action.confirmName) {
        const dialog = page.getByRole("dialog", { name: action.dialogName, exact: true });
        await dialog.getByRole("button", { name: action.confirmName, exact: true }).click({ timeout: timeoutMs });
      }

      if (step.op && Object.keys(step.params ?? {}).length > 0) {
        // Every submission this click sent is checked, not just one per operation.
        const submissions = await waitForActionRequests(page, observer, boundary, {
          matches: (record) => record.kind === "operation" && record.op === step.op,
          counts: () => true,
          request: `POST /v1/ops/${step.op}`,
          description: `POST /v1/ops/${step.op} submission`,
          timeoutMs,
          signal,
        });
        for (const record of submissions) {
          assertSubmittedPayloadMatches(step.op, step.params, record.payload, { resolvedInputs, workspace, outDir });
          verifiedRequests.add(record.sequence);
          log(
            `Verified submitted payload for ${step.op} matches all ${Object.keys(step.params).length} declared params`
          );
        }
      } else {
        await page.waitForTimeout(150);
      }
      log(`Action submit-task: ${action.buttonName ?? "primary action"}`);
      break;
    }
  }
}

/**
 * Waits for an observed operation to reach the expected status.
 * Never treats `"submitted"` (or `"running"`) as `"succeeded"`.
 */
export async function assertApiOpStatus({
  op,
  expected = "ok",
  observer,
  timeoutMs = 10_000,
  wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  signal,
  log = () => {},
}) {
  const deadline = Date.now() + (expected === "succeeded" ? timeoutMs : Math.min(timeoutMs, 10_000));
  while (Date.now() < deadline) {
    if (signal?.aborted) throw createAbortError();
    const seen = observer.getObservedOps().get(op);
    if (seen) {
      if (expected === "ok" && ["ok", "submitted", "running", "succeeded"].includes(seen)) {
        log(`Assert api-op: ${op} (${seen})`);
        return seen;
      }
      if (expected === "submitted" && ["submitted", "running", "succeeded"].includes(seen)) {
        log(`Assert api-op: ${op} (${seen})`);
        return seen;
      }
      if (expected === "succeeded") {
        if (seen === "succeeded") {
          log(`Assert api-op: ${op} (${seen})`);
          return seen;
        }
        if (seen === "failed" || seen === "cancelled" || seen === "interrupted") {
          throw new Error(`Expected operation "${op}" with status "succeeded", observed terminal "${seen}"`);
        }
      }
    }
    if (expected === "succeeded" && typeof observer.pollOpStatus === "function") {
      await observer.pollOpStatus(op, { deadline });
    }
    const remaining = deadline - Date.now();
    if (remaining > 0) await wait(Math.min(50, remaining));
  }
  const seen = observer.getObservedOps().get(op) ?? "none";
  throw new Error(`Expected operation "${op}" with status "${expected}", observed "${seen}"`);
}

async function runAssertion(page, assertion, { observer, timeoutMs, signal, log }) {
  if (signal?.aborted) throw createAbortError();
  switch (assertion.type) {
    case "url": {
      const parsed = new URL(page.url());
      const current = `${parsed.pathname}${parsed.search}`;
      const matches = assertion.exact ? current === assertion.pattern : current.includes(assertion.pattern);
      if (!matches) {
        throw new Error(
          `URL assertion failed: expected "${current}" to ${assertion.exact ? "equal" : "include"} "${assertion.pattern}"`
        );
      }
      log(`Assert url: matched "${assertion.pattern}"`);
      break;
    }
    case "heading": {
      const heading = page.getByRole("heading", { name: assertion.name, exact: assertion.exact }).first();
      await heading.waitFor({ state: "visible", timeout: timeoutMs });
      log(`Assert heading: "${assertion.name}"`);
      break;
    }
    case "text": {
      const scope = assertion.region ? page.getByRole("region", { name: assertion.region, exact: true }) : page;
      const target = scope.getByText(assertion.text, { exact: assertion.exact }).first();
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      log(`Assert text: "${assertion.text}"`);
      break;
    }
    case "visible": {
      const target = locateTarget(page, assertion).first();
      await target.waitFor({ state: "visible", timeout: timeoutMs });
      log(`Assert visible: role=${assertion.role} name=${assertion.name ?? "*"}`);
      break;
    }
    case "absent": {
      const target = locateTarget(page, assertion);
      const count = await target.count();
      if (count !== 0) {
        throw new Error(`Absent assertion failed: found ${count} matching element(s)`);
      }
      log(`Assert absent: ok`);
      break;
    }
    case "job-result": {
      const deadline = Date.now() + timeoutMs;
      const jobId = observer.getLastSubmittedJobId?.(assertion.op);
      if (!jobId) throw new Error(`No submitted job ID recorded for "${assertion.op}"`);
      const result = page
        .locator(`li[data-job-id=${JSON.stringify(jobId)}]`)
        .getByRole("link")
        .first();
      await result.waitFor({ state: "visible", timeout: timeoutMs });
      if (assertion.status) {
        for (;;) {
          if (signal?.aborted) throw createAbortError();
          const status = observer.getJobStatus(jobId);
          const failed = TERMINAL_JOB_STATUSES.has(status) && status !== "succeeded";
          if (!failed && (assertion.status !== "succeeded" || status === "succeeded")) break;
          if (failed || Date.now() >= deadline) {
            throw new Error(
              `Expected job "${jobId}" with status "${assertion.status}", observed "${status ?? "none"}"`
            );
          }
          await observer.pollJobStatus?.(jobId, { deadline });
          const remaining = deadline - Date.now();
          if (remaining > 0) await page.waitForTimeout(Math.min(50, remaining));
        }
      }
      log(`Assert job-result: ${assertion.op} (${jobId})`);
      break;
    }
    case "no-horizontal-overflow": {
      const main = page.getByRole("main");
      await main.waitFor({ state: "visible", timeout: timeoutMs });
      const metrics = await main.evaluate((element) => ({
        scrollWidth: element.scrollWidth,
        clientWidth: element.clientWidth,
      }));
      if (metrics.scrollWidth > metrics.clientWidth) {
        throw new Error(`Main scrolls horizontally: ${metrics.scrollWidth}px of content in ${metrics.clientWidth}px`);
      }
      log(`Assert no-horizontal-overflow: ${metrics.scrollWidth}px <= ${metrics.clientWidth}px`);
      break;
    }
    case "api-op": {
      await assertApiOpStatus({
        op: assertion.op,
        expected: assertion.status ?? "ok",
        observer,
        timeoutMs,
        wait: (ms) => page.waitForTimeout(ms),
        signal,
        log,
      });
      break;
    }
  }
}

/** Executes one validated plan step in Playwright and returns step timing + observed ops. */
export async function executeBrowserStep(
  page,
  step,
  { baseUrl, observer, resolvedInputs, workspace, outDir, signal, log }
) {
  if (signal?.aborted) throw createAbortError();
  observer.clearStepOps();
  const stepBoundary = observer.getRequestBoundary();
  const verifiedRequests = new Set();
  const targetUrl = `${baseUrl}${step.route}`;
  log(`Navigate: ${targetUrl} (kind=${step.kind}${step.op ? `, op=${step.op}` : ""})`);
  await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: step.timeoutMs });
  await page.getByRole("main").waitFor({ state: "visible", timeout: step.timeoutMs });

  const actionContext = {
    step,
    observer,
    resolvedInputs,
    workspace,
    outDir,
    timeoutMs: step.timeoutMs,
    signal,
    log,
    verifiedRequests,
    toolParamsApplied: false,
  };
  for (const action of step.actions) {
    await runAction(page, action, actionContext);
  }
  for (const assertion of step.assertions) {
    await runAssertion(page, assertion, { observer, timeoutMs: step.timeoutMs, signal, log });
  }
  await assertStepJobRequestsVerified(page, step, stepBoundary, {
    observer,
    resolvedInputs,
    workspace,
    outDir,
    timeoutMs: step.timeoutMs,
    signal,
    verifiedRequests,
  });

  return [...observer.getObservedOps().entries()].map(([op, status]) => ({ op, status }));
}
