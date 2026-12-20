import assert from "node:assert/strict";
import test from "node:test";
import { analyses, analysisPeople } from "../src/batch/analyses.ts";
import { JobRequestError } from "../src/jobs/api.ts";
import type { GenomeFile, Person } from "../src/library.ts";
import type { RepairHint } from "../src/repair.ts";
import { calcLaunchKey, classifyCalcPreflight, onlineOnlyFromPlan } from "../src/routes/library/person-calc.ts";
import * as repairPlan from "../src/routes/library/repair-plan.ts";
import { fixReviewRepairs, indexRepair, showReviewAddIndex } from "../src/routes/library/repair-plan.ts";
import { dependencyLocation, dependencyTarget } from "../src/settings/dependency-route.ts";
import { ApiError, type Estimate } from "../src/tools/api.ts";
import * as inlineRepair from "../src/tools/inline-repair.ts";
import {
  activeRepair,
  canInlineRepair,
  forgetActiveRepair,
  inlineRepairLabel,
  inlineRepairQueuedMessage,
  isInPlaceRepair,
  isOnlineOnlyRefusal,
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
    canInlineRepair({ op: "ref/get", path: "/ref", params: { genome: "hs38" }, requires_consent: true }, ""),
    false
  );
  assert.equal(canInlineRepair({ op: "ref/list", path: "/ref", params: {} }, ""), false);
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
  assert.equal(inlineRepairLabel(vcfSortHint), "Sort and index");
  assert.equal(inlineRepairQueuedMessage(indexHint), "Index job submitted.");
  assert.equal(inlineRepairQueuedMessage(vcfSortHint), "Sort and index queued.");
  assert.equal(inlineRepairQueuedMessage(compressHint), "Copy and index queued.");
  assert.equal(inlineRepairQueuedMessage(sortHint), "Repair job queued.");
});

test("fixReviewRepairs offers only server repair hints for copy-name conflicts, never synthesizes reads/sort, and preserves AddIndex", () => {
  const existingCopyBlocker = "A compressed file with this name already exists. It won't be replaced.";
  const existingCopyIndexBlocker = "An existing index uses the compressed copy's name. It won't be replaced.";
  const existingSortedBlocker = "A sorted file with this name already exists. It won't be replaced.";
  const existingSortedIndexBlocker = "An existing index uses the sorted copy's name. It won't be replaced.";
  const unwritableFolderBlocker = "The file's folder isn't writable.";
  const unwritableIndexBlocker = "The file's folder isn't writable. Use a copy in a writable folder to make an index.";

  for (const [tag, name, blocker] of [
    ["VCF", "high_impact_variants.vcf", existingCopyBlocker],
    ["gVCF", "sample.g.vcf", existingCopyBlocker],
    ["BCF", "calls.bcf", existingCopyIndexBlocker],
  ] as const) {
    const blocked = makeFile({
      tag,
      name,
      location: `/fixture/mahyar/${name}`,
      readiness: { index_blocker: blocker },
    });
    assert.equal(showReviewAddIndex(blocked), false);
    // #2888: never synthesize a sorted copy; its name may be taken too, so only server hints are offered.
    assert.deepEqual(fixReviewRepairs(blocked), []);
    const hint: RepairHint = {
      op: "vcf/sort",
      path: `/fixture/mahyar/${name}`,
      params: { input: `/fixture/mahyar/${name}`, new_copy: true },
    };
    const repairs = fixReviewRepairs({ ...blocked, readiness: { index_blocker: blocker, repairs: [hint] } });
    assert.deepEqual(repairs, [hint]);
    const [firstRepair] = repairs;
    assert.ok(firstRepair);
    assert.equal(canInlineRepair(firstRepair), true);
    assert.equal(isInPlaceRepair(firstRepair), false);
  }

  // Sorted-destination-exists and unwritable-folder blockers must NOT synthesize vcf/sort (keep tool-form fallback).
  for (const blocker of [
    existingSortedBlocker,
    existingSortedIndexBlocker,
    unwritableFolderBlocker,
    unwritableIndexBlocker,
    "The file's folder isn't allowed for writes by this app.",
  ]) {
    const blocked = makeFile({
      tag: "VCF",
      name: "blocked.vcf",
      location: "/fixture/mahyar/blocked.vcf",
      readiness: { index_blocker: blocker },
    });
    assert.equal(showReviewAddIndex(blocked), false);
    assert.deepEqual(
      fixReviewRepairs(blocked),
      [],
      `Blocker "${blocker}" must fall back to the tool form rather than synthesizing inline vcf/sort`
    );
  }

  // Unsorted VCF handled by AddIndex (quick_sort, no index_blocker) stays on AddIndex without duplicate button.
  const quickSortVcf = makeFile({
    name: "unsorted.vcf.gz",
    location: "/fixture/unsorted.vcf.gz",
    readiness: {
      coordinate_sorted: false,
      quick_sort: true,
      repairs: [
        {
          op: "vcf/sort",
          path: "/fixture/unsorted.vcf.gz",
          params: { input: "/fixture/unsorted.vcf.gz", new_copy: true },
        },
      ],
    },
  });
  assert.equal(showReviewAddIndex(quickSortVcf), true);
  assert.deepEqual(fixReviewRepairs(quickSortVcf), []);

  // Backend-supplied vcf/sort with new_copy: true alongside an index_blocker is surfaced inline.
  const explicitBlockedSort = makeFile({
    name: "nucleus_dna_download.vcf",
    location: "/fixture/nucleus_dna_download.vcf",
    readiness: {
      index_blocker: existingCopyBlocker,
      repairs: [
        {
          op: "vcf/sort",
          path: "/fixture/nucleus_dna_download.vcf",
          params: { input: "/fixture/nucleus_dna_download.vcf", new_copy: true },
        },
      ],
    },
  });
  assert.equal(showReviewAddIndex(explicitBlockedSort), false);
  assert.equal(fixReviewRepairs(explicitBlockedSort).length, 1);
  assert.equal(fixReviewRepairs(explicitBlockedSort)[0]?.params.new_copy, true);

  // Unsorted alignment WITHOUT an explicit daemon repair hint (e.g. invalid trailer) must never synthesize reads/sort.
  const unsortedDamagedBam = makeFile({
    tag: "BAM",
    name: "unsorted_bad_trailer.bam",
    location: "/fixture/unsorted_bad_trailer.bam",
    readiness: { coordinate_sorted: false, index_blocker: unwritableFolderBlocker },
  });
  assert.deepEqual(fixReviewRepairs(unsortedDamagedBam), []);

  // Explicit daemon reads/sort repair hint continues to work inline.
  const unsortedHintedBam = makeFile({
    tag: "BAM",
    name: "unsorted.bam",
    location: "/fixture/unsorted.bam",
    readiness: {
      coordinate_sorted: false,
      repairs: [{ op: "reads/sort", path: "/fixture/unsorted.bam", params: { input: "/fixture/unsorted.bam" } }],
    },
  });
  assert.deepEqual(fixReviewRepairs(unsortedHintedBam), [
    { op: "reads/sort", path: "/fixture/unsorted.bam", params: { input: "/fixture/unsorted.bam" } },
  ]);

  const sortedBlockedBam = makeFile({
    tag: "BAM",
    name: "sorted.bam",
    location: "/fixture/sorted.bam",
    readiness: { coordinate_sorted: true, index_blocker: unwritableFolderBlocker },
  });
  assert.deepEqual(fixReviewRepairs(sortedBlockedBam), []);

  // Damaged variant_problem or missing/non-local paths never synthesize an inline repair.
  assert.deepEqual(
    fixReviewRepairs(
      makeFile({
        location: "/fixture/cut.vcf",
        readiness: { variant_problem: "Truncated VCF", index_blocker: existingCopyBlocker },
      })
    ),
    []
  );
  assert.deepEqual(
    fixReviewRepairs(makeFile({ location: undefined, readiness: { index_blocker: existingCopyBlocker } })),
    []
  );
  assert.deepEqual(
    fixReviewRepairs(makeFile({ location: "relative/file.vcf", readiness: { index_blocker: existingCopyBlocker } })),
    []
  );
});

test("downloadTarget maps consent-required ref/get catalog hints to PublicDataPrompt without guessing unknown FASTAs", () => {
  const catalogRef = {
    code: "reference_unconfirmed",
    severity: "error" as const,
    message: "Reference hs38 is not installed.",
    repair: {
      op: "ref/get" as const,
      path: "/ref/hs38.fa",
      params: { genome: "hs38" },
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
      repair: { op: "ref/list", path: "/ref", params: {} },
    }),
    undefined
  );
  assert.equal(
    downloadTarget({
      code: "reference_unconfirmed",
      severity: "error",
      message: "Missing consent flag.",
      repair: { op: "ref/get", path: "/ref/hs38.fa", params: { genome: "hs38" } },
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
  const coverage = analyses.find((item) => item.op === "qc/coverage");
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

test("submitRepairOnce releases reservation on 409 file_online_only and forwards online-only approval on retry", async (t) => {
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

  const digest = "c".repeat(64);
  const urls: string[] = [];
  globalThis.fetch = (input) => {
    urls.push(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
    if (urls.length === 1) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            error: { code: "file_online_only", message: "Download file first." },
            online_only: { files: ["cloud.vcf"], references: [], digest },
          }),
          { status: 409, headers: { "content-type": "application/json" } }
        )
      );
    }
    return Promise.resolve(
      new Response(JSON.stringify({ id: "repair-online-2" }), {
        status: 202,
        headers: { "content-type": "application/json" },
      })
    );
  };

  const repair = {
    op: "vcf/sort" as const,
    path: "/cloud/cloud.vcf",
    params: { input: "/cloud/cloud.vcf", new_copy: true },
  };
  const key = repairKey(repair);
  t.after(() => forgetActiveRepair(key, "repair-online-2"));

  const first = await submitRepairOnce(key, repair, "repair-online-1", { surface: "library" });
  assert.equal(first.kind, "refused");
  assert.equal(activeRepair(key), undefined, "409 refusal must clear active reservation so approved retry can run");

  const second = await submitRepairOnce(key, repair, "repair-online-2", { surface: "library" }, { digest });
  assert.deepEqual(second, { kind: "started", id: "repair-online-2" });
  const retryTarget = urls[1];
  assert.ok(retryTarget);
  const retryUrl = new URL(retryTarget);
  assert.equal(retryUrl.searchParams.get("allow_online_only"), "1");
  assert.equal(retryUrl.searchParams.get("online_only_digest"), digest);
});

test("isOnlineOnlyRefusal classifies 409 file_online_only and structured 409 reference_unconfirmed only", () => {
  const digest = "b".repeat(64);
  const disclosure = { files: [], references: ["/cloud/refs/genomes"], digest };
  assert.equal(isOnlineOnlyRefusal(new ApiError(409, "file_online_only", "Online only.")), true);
  assert.equal(isOnlineOnlyRefusal(new ApiError(409, "file_online_only", "Online only.", disclosure)), true);
  assert.equal(isOnlineOnlyRefusal(new ApiError(409, "reference_unconfirmed", "Unconfirmed.", disclosure)), true);
  assert.equal(
    isOnlineOnlyRefusal(new ApiError(409, "reference_unconfirmed", "Missing ref without disclosure.")),
    false
  );
  assert.equal(isOnlineOnlyRefusal(new ApiError(400, "reference_unconfirmed", "Missing ref.", disclosure)), false);
  assert.equal(isOnlineOnlyRefusal(new Error("generic")), false);
});

test("waitForRepairJob reports queued and running statuses via onStatus before resolving", async () => {
  const controller = new AbortController();
  const statuses: string[] = [];
  const sequence = ["queued", "running", "succeeded"] as const;
  let index = 0;
  const mockApi = {
    get: (id: string) => {
      const status = sequence[Math.min(index, sequence.length - 1)];
      index += 1;
      return Promise.resolve({ id, op: "vcf/sort", status, created: "2026-12-15T10:00:00Z" });
    },
  };

  const outcome = await waitForRepairJob("repair-status-1", controller.signal, mockApi as never, 5, {
    onStatus: (status) => statuses.push(status),
  });
  assert.equal(outcome, "succeeded");
  assert.deepEqual(statuses, ["queued", "running", "succeeded"]);
});

test("verifyIndexRepair offers fast verification only for stale indexes across BAM, CRAM, VCF, gVCF, and BCF", async () => {
  const { resolveLiveFixes, staleIndexRebuildRepair, verifyIndexRepair } = repairPlan;
  const { isVerifyIndexRepair, verifyRepairFor, verifyRepairOutcome } = inlineRepair;
  assert.equal(typeof verifyIndexRepair, "function");
  assert.equal(typeof staleIndexRebuildRepair, "function");
  assert.equal(typeof resolveLiveFixes, "function");
  assert.equal(typeof isVerifyIndexRepair, "function");
  assert.equal(typeof verifyRepairFor, "function");
  assert.equal(typeof verifyRepairOutcome, "function");
  const staleVcf = makeFile({
    tag: "VCF",
    location: "/fixture/sample.vcf.gz",
    readiness: { index: "stale" },
  });
  const vcfVerify = verifyIndexRepair(staleVcf);
  assert.deepEqual(vcfVerify, {
    op: "vcf/index",
    path: "/fixture/sample.vcf.gz",
    params: { input: "/fixture/sample.vcf.gz", verify: true },
  });
  assert.deepEqual(staleIndexRebuildRepair(staleVcf), {
    op: "vcf/index",
    path: "/fixture/sample.vcf.gz",
    params: { input: "/fixture/sample.vcf.gz" },
  });
  assert.equal(isVerifyIndexRepair(vcfVerify), true);
  assert.equal(inlineRepairLabel(vcfVerify), "Verify index");
  assert.equal(inlineRepairQueuedMessage(vcfVerify), "Verifying index…");
  assert.equal(canInlineRepair(vcfVerify), true);
  assert.equal(isInPlaceRepair(vcfVerify), true);

  const staleCram = makeFile({
    tag: "CRAM",
    name: "sample.cram",
    location: "/fixture/sample.cram",
    readiness: { index: "stale", coordinate_sorted: true },
  });
  assert.deepEqual(verifyIndexRepair(staleCram), {
    op: "reads/index",
    path: "/fixture/sample.cram",
    params: { input: "/fixture/sample.cram", verify: true },
  });

  // Never offer Verify index when index is missing, unsorted, blocked, or corrupt.
  const missingVcf = makeFile({
    tag: "VCF",
    location: "/fixture/missing.vcf.gz",
    readiness: { index: "missing" },
  });
  assert.equal(verifyIndexRepair(missingVcf), undefined);
  assert.equal(staleIndexRebuildRepair(missingVcf), undefined);

  const unsortedStaleBam = makeFile({
    tag: "BAM",
    name: "unsorted.bam",
    location: "/fixture/unsorted.bam",
    readiness: { index: "stale", coordinate_sorted: false },
  });
  assert.equal(verifyIndexRepair(unsortedStaleBam), undefined);

  const blockedStaleVcf = makeFile({
    tag: "VCF",
    location: "/fixture/blocked.vcf.gz",
    readiness: { index: "stale", index_blocker: "Folder is read-only." },
  });
  assert.equal(verifyIndexRepair(blockedStaleVcf), undefined);

  // verifyRepairFor builds a verify variant only for index_stale diagnostics.
  const rebuildHint = { op: "reads/index" as const, path: "/fixture/a.bam", params: { input: "/fixture/a.bam" } };
  assert.deepEqual(verifyRepairFor(rebuildHint, "index_stale"), {
    op: "reads/index",
    path: "/fixture/a.bam",
    params: { input: "/fixture/a.bam", verify: true },
  });
  assert.equal(verifyRepairFor(rebuildHint, "index_missing"), undefined);
  assert.equal(verifyRepairFor(rebuildHint, "index_mismatch"), undefined);

  // waitForRepairJob surfaces terminal job error through onTerminal.
  let terminalError = "";
  const controller = new AbortController();
  const failApi = {
    get: (id: string) =>
      Promise.resolve({
        id,
        op: "vcf/index",
        status: "failed",
        error: { message: "Index verification failed for sample.vcf.gz: corrupt TBI." },
        created: "2026-12-15T10:00:00Z",
      }),
  };
  const failedOutcome = await waitForRepairJob("verify-fail-1", controller.signal, failApi as never, 5, {
    onTerminal: (job) => {
      terminalError = job.error?.message ?? "";
    },
  });
  assert.equal(failedOutcome, "failed");
  assert.equal(terminalError, "Index verification failed for sample.vcf.gz: corrupt TBI.");

  // verifyRepairOutcome distinguishes refreshed vs valid-but-not-refreshed (read-only/clamped).
  assert.deepEqual(
    verifyRepairOutcome({
      id: "verify-ok-1",
      op: "reads/index",
      status: "succeeded",
      created: "2026-12-15T10:00:00Z",
      result: { metrics: { index_valid: true, timestamp_refreshed: true } },
    }),
    { refreshed: true }
  );
  assert.deepEqual(
    verifyRepairOutcome({
      id: "verify-ro-1",
      op: "reads/index",
      status: "succeeded",
      created: "2026-12-15T10:00:00Z",
      result: {
        metrics: {
          index_valid: true,
          timestamp_refreshed: false,
          reason: "Index is valid, but its timestamp could not be updated (read-only filesystem or permission denied).",
        },
      },
    }),
    {
      refreshed: false,
      note: "Index is valid, but its timestamp could not be updated (read-only filesystem or permission denied).",
    }
  );
  assert.deepEqual(
    verifyRepairOutcome({
      id: "verify-ro-2",
      op: "reads/index",
      status: "succeeded",
      created: "2026-12-15T10:00:00Z",
      result: { metrics: { index_valid: true, timestamp_refreshed: false } },
    }),
    {
      refreshed: false,
      note: "Index looks valid, but its timestamp could not be updated.",
    }
  );
  // Absent timestamp_refreshed must be treated as unknown, never as confirmed refresh.
  assert.deepEqual(
    verifyRepairOutcome({
      id: "verify-unknown-1",
      op: "reads/index",
      status: "succeeded",
      created: "2026-12-15T10:00:00Z",
    }),
    { refreshed: "unknown" }
  );

  // resolveLiveFixes reflects missing -> ready even when main-file generation is unchanged,
  // while preserving only explicitly tagged syntheticMissing viewer overrides.
  const missingFile = makeFile({
    id: "f-missing",
    generation: "gen-1",
    status: "needs_fix",
    readiness: { index: "missing" },
  });
  const refreshedReady = makeFile({
    id: "f-missing",
    generation: "gen-1",
    status: "ready",
    readiness: { index: "present" },
  });
  const ordinary = resolveLiveFixes([{ file: missingFile }], [refreshedReady]);
  assert.equal(ordinary?.[0]?.status, "ready");
  assert.equal(ordinary?.[0]?.readiness?.index, "present");

  const viewerSynthetic = resolveLiveFixes([{ file: missingFile, syntheticMissing: true }], [refreshedReady]);
  assert.equal(viewerSynthetic?.[0]?.readiness?.index, "missing");

  const refreshedNewGen = makeFile({
    id: "f-missing",
    generation: "gen-2",
    status: "ready",
    readiness: { index: "present" },
  });
  const viewerAfterGenChange = resolveLiveFixes([{ file: missingFile, syntheticMissing: true }], [refreshedNewGen]);
  assert.equal(viewerAfterGenChange?.[0]?.readiness?.index, "present");
});
