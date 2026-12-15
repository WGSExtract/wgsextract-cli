import assert from "node:assert/strict";
import test from "node:test";
import { analyses, analysisPeople } from "../src/batch/analyses.ts";
import { JobRequestError } from "../src/jobs/api.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import { calcLaunchKey, classifyCalcPreflight, onlineOnlyFromPlan } from "../src/routes/library/person-calc.ts";
import { indexRepair } from "../src/routes/library/repair-plan.ts";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import type { Estimate } from "../src/tools/api.ts";
import {
  activeRepair,
  canInlineRepair,
  forgetActiveRepair,
  inlineRepairLabel,
  isInPlaceRepair,
  rememberActiveRepair,
  repairKey,
  reserveActiveRepair,
  submitRepairOnce,
  waitForRepairJob,
} from "../src/tools/inline-repair.ts";
import { downloadTarget } from "../src/tools/public-data.ts";

function makeEstimate(overrides: Partial<Estimate> = {}): Estimate {
  return {
    ready: false,
    diagnostics: [],
    steps: [],
    output_bytes: null,
    temp_bytes: null,
    memory_bytes: null,
    download_bytes: null,
    uncertainty: [],
    ...overrides,
  };
}

function makeFile(overrides: Partial<GenomeFile> = {}): GenomeFile {
  return {
    id: "file-1",
    name: "sample.vcf.gz",
    location: "/fixture/sample.vcf.gz",
    path: "/fixture/sample.vcf.gz",
    tag: "VCF",
    size_gb: 0.2,
    status: "needs_fix",
    ...overrides,
  };
}

test("classifyCalcPreflight attaches PublicDataPrompt target and omits dead-end Reference data link for Yleaf/Haplogrep", () => {
  const yPlan = makeEstimate({
    diagnostics: [
      {
        code: "analysis_data_missing",
        severity: "error",
        message: "Missing local analysis data: yfull positions.",
        download: { kind: "analysis", id: "lineage/y", label: "Yleaf tree and marker tables" },
      },
    ],
  });
  const yErr = classifyCalcPreflight(yPlan, "blocked", {
    params: { input: "/fixture/ken.cram", download: false, network: "off" },
    origin: { surface: "person", people: ["Ken McDonald"] },
    inputName: "ken.cram",
  });
  assert.deepEqual(yErr.download, { kind: "analysis", id: "lineage/y", label: "Yleaf tree and marker tables" });
  assert.equal(yErr.needsReferenceData, false);
  assert.deepEqual(yErr.params, { input: "/fixture/ken.cram", download: false, network: "off" });
  assert.deepEqual(yErr.origin, { surface: "person", people: ["Ken McDonald"] });
  assert.equal(yErr.diagnostics?.length, 1);

  const mtPlan = makeEstimate({
    diagnostics: [
      {
        code: "analysis_data_missing",
        severity: "error",
        message: "Missing local analysis data: Haplogrep tree phylotree-fu-rcrs@1.2.",
        download: { kind: "analysis", id: "lineage/mt", label: "Haplogrep tree phylotree-fu-rcrs@1.2" },
      },
    ],
  });
  const mtErr = classifyCalcPreflight(mtPlan, "blocked");
  assert.equal(mtErr.download?.id, "lineage/mt");
  assert.equal(mtErr.needsReferenceData, false);

  const ancestryPlan = makeEstimate({
    diagnostics: [
      {
        code: "analysis_data_missing",
        severity: "error",
        message: "Missing local analysis data: HGDP+1KG ancestry reference.",
        download: { kind: "analysis", id: "ancestry/admixture", label: "HGDP+1KG ancestry reference" },
      },
    ],
  });
  const ancestryErr = classifyCalcPreflight(ancestryPlan, "blocked");
  assert.equal(ancestryErr.download?.id, "ancestry/admixture");
  assert.equal(ancestryErr.needsReferenceData, true);
});

test("onlineOnlyFromPlan extracts deduplicated filenames, reference folders, and digest", () => {
  const plan = makeEstimate({
    ready: true,
    online_only_digest: "a".repeat(64),
    online_only_references: ["/cloud/refs/hs38.fa"],
    diagnostics: [
      { code: "input_online_only", severity: "warning", path: "/cloud/ken.cram", message: "Online only" },
      { code: "input_online_only", severity: "warning", path: "/cloud/ken.cram", message: "Duplicate" },
    ],
  });
  const info = onlineOnlyFromPlan(plan, "fallback.cram", true);
  assert.deepEqual(info, {
    name: "ken.cram",
    references: ["/cloud/refs/hs38.fa"],
    digest: "a".repeat(64),
    changed: true,
  });
  assert.equal(onlineOnlyFromPlan(makeEstimate({ ready: true }), "fallback.cram"), undefined);
});

test("canInlineRepair, isInPlaceRepair, repairKey, and inlineRepairLabel gate executable repairs and persistence", () => {
  const indexHint = { op: "vcf/index" as const, path: "/fixture/a.vcf.gz", params: { input: "/fixture/a.vcf.gz" } };
  const sortHint = { op: "reads/sort" as const, path: "/fixture/a.bam", params: { input: "/fixture/a.bam" } };
  const vcfSortHint = {
    op: "vcf/sort" as const,
    path: "/fixture/a.vcf.gz",
    params: { input: "/fixture/a.vcf.gz", new_copy: true },
  };
  const compressHint = {
    op: "vcf/compress" as const,
    path: "/fixture/a.vcf",
    params: { input: "/fixture/a.vcf", new_copy: true },
  };
  const refIndexHint = {
    op: "ref/index" as const,
    path: "/ref/hs38.fa",
    params: { ref: "/ref/hs38.fa", download: false },
  };
  assert.equal(canInlineRepair(indexHint, "lineage/y"), true);
  assert.equal(canInlineRepair(indexHint, "vcf/index"), false);
  assert.equal(
    canInlineRepair({ op: "ref/library", path: "/ref", params: { install: "hs38" }, requires_consent: true }, ""),
    false
  );
  assert.equal(canInlineRepair({ op: "ref/library-list", path: "/ref", params: {} }, ""), false);
  assert.equal(isInPlaceRepair(indexHint), true);
  assert.equal(isInPlaceRepair(refIndexHint), true);
  assert.equal(isInPlaceRepair(sortHint), false);
  assert.equal(isInPlaceRepair(vcfSortHint), false);
  assert.equal(isInPlaceRepair(compressHint), false);

  const keyA = repairKey(vcfSortHint);
  const keyB = repairKey({
    op: "vcf/sort",
    path: "/fixture/a.vcf.gz",
    params: { new_copy: true, input: "/fixture/a.vcf.gz" },
  });
  assert.equal(keyA, keyB);
  reserveActiveRepair(keyA, "repair-job-42");
  assert.deepEqual(activeRepair(keyB), { id: "repair-job-42", state: "submitting" });
  rememberActiveRepair(keyA, "repair-job-42", false);
  assert.deepEqual(activeRepair(keyB), { id: "repair-job-42", state: "running" });
  forgetActiveRepair(keyB, "wrong-id");
  assert.ok(activeRepair(keyA));
  forgetActiveRepair(keyB, "repair-job-42");
  assert.equal(activeRepair(keyA), undefined);

  assert.notEqual(
    calcLaunchKey("lineage/y", "person-1", "/fixture/fileA.cram"),
    calcLaunchKey("lineage/y", "person-1", "/fixture/fileB.cram")
  );

  assert.equal(inlineRepairLabel(indexHint, "index_stale"), "Rebuild index");
  assert.equal(inlineRepairLabel(indexHint, "index_mismatch"), "Rebuild index");
  assert.equal(inlineRepairLabel(indexHint, "index_missing"), "Build variant index");
  assert.equal(inlineRepairLabel(sortHint), "Coordinate-sort and index");
});

test("downloadTarget maps consent-required ref/library catalog hints to PublicDataPrompt without guessing unknown FASTAs", () => {
  const catalogRef = {
    code: "reference_unconfirmed",
    severity: "error" as const,
    message: "Reference hs38 is not installed.",
    repair: {
      op: "ref/library" as const,
      path: "/ref/hs38.fa",
      params: { install: "hs38" },
      requires_consent: true as const,
    },
  };
  assert.deepEqual(downloadTarget(catalogRef), { kind: "reference", id: "hs38", label: "hs38" });
  const preflightErr = classifyCalcPreflight(makeEstimate({ diagnostics: [catalogRef] }), "blocked");
  assert.deepEqual(preflightErr.download, { kind: "reference", id: "hs38", label: "hs38" });
  assert.equal(preflightErr.needsReferenceData, false);

  // Unknown FASTA or non-consent repair must never synthesize a download target.
  assert.equal(
    downloadTarget({
      code: "reference_unconfirmed",
      severity: "error",
      message: "No local FASTA matches.",
      repair: { op: "ref/library-list", path: "/ref", params: {} },
    }),
    undefined
  );
  assert.equal(
    downloadTarget({
      code: "reference_unconfirmed",
      severity: "error",
      message: "Missing consent flag.",
      repair: { op: "ref/library", path: "/ref/hs38.fa", params: { install: "hs38" } },
    }),
    undefined
  );
});

test("indexRepair handles stale indexes across VCF, gVCF, BCF, BAM, and CRAM", () => {
  for (const [tag, name, expectedOp] of [
    ["VCF", "significant_cnv_ladan.vcf.gz", "vcf/index"],
    ["gVCF", "sample.g.vcf.gz", "vcf/index"],
    ["BCF", "sample.bcf", "vcf/index"],
    ["BAM", "sample.bam", "reads/index"],
    ["CRAM", "sample.cram", "reads/index"],
  ] as const) {
    const repair = indexRepair(
      makeFile({
        tag,
        name,
        location: `/fixture/${name}`,
        readiness: {
          index: "stale",
          coordinate_sorted: tag === "BAM" || tag === "CRAM" ? true : undefined,
        },
      })
    );
    assert.equal(repair.kind, "eligible", `${tag} stale index should be eligible`);
    assert.equal(repair.op, expectedOp);
    assert.deepEqual(repair.params, { input: `/fixture/${name}` });
  }
});

test("batch analyses skip alignments with a stale index rather than failing later in preflight", () => {
  const coverage = analyses.find((item) => item.op === "info/coverage-sample");
  assert.ok(coverage);
  const staleBam = makeFile({
    id: "stale-bam",
    name: "stale.bam",
    tag: "BAM",
    status: "ready",
    location: "/fixture/stale.bam",
    readiness: { index: "stale", coordinate_sorted: true },
  });
  const owner: Person = { id: "ladan", name: "Ladan", files: [staleBam] };
  const [choice] = analysisPeople(coverage, [owner]);
  assert.equal(choice?.source, undefined);
  assert.match(choice?.reason ?? "", /index/i);
});

test("dependencyTarget preserves Person page return route for tool_missing", () => {
  const from = "people/ken-mcdonald-203lwo";
  const target = dependencyTarget(
    { code: "tool_missing", severity: "error", tool: "samtools", message: "Missing samtools" },
    from
  );
  assert.ok(target);
  assert.match(target.href, /^\/next\/programs\?tool=samtools&from=people%2Fken-mcdonald-203lwo$/);
  assert.deepEqual(dependencyLocation(target.href.slice("/next/".length)), { tool: "samtools", from });
});

test("submitRepairOnce deduplicates a second launch arriving after the first receipt is already active", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const originalDocument = globalThis.document;
  const originalLocation = globalThis.location;
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
    globalThis.document = originalDocument;
    globalThis.location = originalLocation;
  });
  Object.defineProperty(globalThis, "location", {
    value: { origin: "http://127.0.0.1:8787" },
    configurable: true,
    writable: true,
  });
  Object.defineProperty(globalThis, "window", { value: {}, configurable: true, writable: true });
  Object.defineProperty(globalThis, "document", {
    value: { querySelector: () => null },
    configurable: true,
    writable: true,
  });

  let postCount = 0;
  globalThis.fetch = () => {
    postCount += 1;
    return Promise.resolve(
      new Response(JSON.stringify({ id: "repair-job-first" }), {
        status: 202,
        headers: { "content-type": "application/json" },
      })
    );
  };

  const repair = { op: "reads/index" as const, path: "/fixture/dup.cram", params: { input: "/fixture/dup.cram" } };
  const key = repairKey(repair);
  t.after(() => forgetActiveRepair(key, "repair-job-first"));

  const first = await submitRepairOnce(key, repair, "repair-job-first", { surface: "person" });
  // Simulate a second estimate resolving after the first receipt cleared inflightRepairs.
  const second = await submitRepairOnce(key, repair, "repair-job-second", { surface: "person" });
  assert.deepEqual(first, { kind: "started", id: "repair-job-first" });
  assert.deepEqual(second, { kind: "started", id: "repair-job-first" });
  assert.equal(postCount, 1, "Must never POST a second repair while the first is active");
  assert.deepEqual(activeRepair(key), { id: "repair-job-first", state: "running" });
});

test("waitForRepairJob retries after a transient GET failure and resolves on terminal status", async () => {
  const controller = new AbortController();
  let calls = 0;
  let transientNotified = 0;
  let recoveredNotified = 0;
  const mockApi = {
    get: (id: string) => {
      calls += 1;
      if (calls === 1) return Promise.reject(new Error("503 transient failure"));
      return Promise.resolve({ id, op: "reads/index", status: "succeeded", created: "2026-12-15T10:00:00Z" });
    },
  };

  const outcome = await waitForRepairJob("repair-transient-1", controller.signal, mockApi as never, 10, {
    retryMs: 15,
    onTransientError: () => {
      transientNotified += 1;
    },
    onRecovered: () => {
      recoveredNotified += 1;
    },
  });
  assert.equal(outcome, "succeeded");
  assert.equal(calls, 2);
  assert.equal(transientNotified, 1);
  assert.equal(recoveredNotified, 1);
});

test("waitForRepairJob stops immediately without retrying on JobRequestError(404, unknown_job)", async () => {
  const controller = new AbortController();
  let calls = 0;
  let transientNotified = 0;
  const mockApi = {
    get: () => {
      calls += 1;
      return Promise.reject(new JobRequestError(404, "unknown_job"));
    },
  };

  await assert.rejects(
    () =>
      waitForRepairJob("repair-missing-1", controller.signal, mockApi as never, 10, {
        retryMs: 15,
        onTransientError: () => {
          transientNotified += 1;
        },
      }),
    (error: unknown) => error instanceof JobRequestError && error.status === 404 && error.code === "unknown_job"
  );
  assert.equal(calls, 1, "Must issue strictly one GET and never retry 404 unknown_job");
  assert.equal(transientNotified, 0);
});
