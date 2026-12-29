import assert from "node:assert/strict";
import test from "node:test";
import { conversionJobParams } from "../src/guided/convert-jobs.ts";
import { conversionChoices, convertRequest } from "../src/guided/convert.ts";
import {
  canRetryMove,
  isScopedConversion,
  isWholeAlignmentConversion,
  keepFollowUpVisible,
  moveOp,
  readEvidence,
  readRecovery,
  recoveryLocation,
  submitFollowUp,
  verifyOp,
  visiblePath,
  type FollowUp,
  type FollowUpJob,
} from "../src/guided/verification.ts";
import { followUpError } from "../src/guided/verification-copy.ts";

test("guided Convert switches from CRAM to BAM without passing CRAM-only settings", () => {
  const input = "/samples/fixture.cram";
  assert.ok(conversionChoices(input).some((item) => item.id === "bam"));
  assert.equal(convertRequest({ input, choice: "cram" }), undefined);
  assert.deepEqual(convertRequest({ input, choice: "bam", version: "3.1" }), {
    input,
    to: "bam",
    network: "off",
  });
});

test("guided Convert sends a fraction for read subsets and refuses invalid or nonlocal inputs", () => {
  const input = "/samples/fixture.bam";
  const choice = "subset" as const;
  for (const percent of [0, 100, NaN, undefined]) {
    assert.equal(convertRequest({ input, choice, percent }), undefined);
  }
  assert.equal(convertRequest({ input: "//files/fixture.bam", choice, percent: 5 }), undefined);
  assert.equal(convertRequest({ input: `${input} `, choice, percent: 5 }), undefined);
  assert.equal(convertRequest({ input, choice, percent: 5, threads: 2.5 }), undefined);
  assert.deepEqual(convertRequest({ input, choice, percent: 12.5 }), { input, fraction: 0.125, network: "off" });
});

test("guided FASTQ export keeps unpaired reads in the run folder", () => {
  const input = "/samples/fixture.bam";
  const op = "reads/convert";
  const defaults = conversionJobParams(op, { input, to: "fastq" }, "one");
  assert.equal(defaults.outdir, undefined);
  assert.equal(defaults.se, "unpaired.fastq.gz");
  assert.equal(defaults.to, "fastq");
  const chosen = conversionJobParams(op, { input, to: "fastq", outdir: "D:\\" }, "two");
  assert.equal(chosen.outdir, "D:\\convert-two");
  assert.equal(chosen.se, "unpaired.fastq.gz");
});

test("guided Convert sends the single From path as read 1 for FASTQ-to-uBAM", () => {
  const input = "/samples/reads_R1.fq.gz";
  const op = "reads/convert";
  assert.deepEqual(
    conversionChoices(input).map(({ id }) => id),
    ["ubam"]
  );
  const request = convertRequest({ input, choice: "ubam", reference: "not-a-path" });
  assert.ok(request);
  assert.equal(request.ref, undefined);
  const plan = conversionJobParams(op, { ...request, r2: "/samples/reads_R2.fq.gz" }, "one");
  assert.equal(plan.input, undefined);
  assert.equal(plan.to, "ubam");
  assert.equal(plan.r1, input);
  assert.equal(plan.r2, "/samples/reads_R2.fq.gz");
  assert.equal(plan.outdir, undefined);
});

for (const suffix of [".fastq.bgz", ".fq.bgz"]) {
  test(`guided Convert accepts ${suffix} as read 1 for FASTQ-to-uBAM`, () => {
    const input = `/samples/reads_R1${suffix}`;
    const op = "reads/convert";
    assert.deepEqual(
      conversionChoices(input).map((choice) => choice.id),
      ["ubam"]
    );
    const request = convertRequest({ input, choice: "ubam" });
    assert.ok(request);
    assert.equal(conversionJobParams(op, request, "one").r1, input);
  });
}

test("guided Convert does not treat a region or gene conversion as the whole alignment", () => {
  for (const scope of [{ region: "chr1:100-200" }, { gene: "BRCA1" }]) {
    assert.equal(isWholeAlignmentConversion("reads/convert", isScopedConversion(scope), "cram"), false);
  }
  assert.equal(isWholeAlignmentConversion("reads/convert", isScopedConversion({}), "cram"), true);
  assert.equal(isWholeAlignmentConversion("reads/convert", isScopedConversion({}), "bam"), true);
  assert.equal(isWholeAlignmentConversion("reads/convert", isScopedConversion({}), "fastq"), false);
  assert.equal(isWholeAlignmentConversion("reads/convert", isScopedConversion({}), "ubam"), false);
});

test("guided Convert only treats matching, complete, successful verification as evidence", () => {
  const file = (path: string) => ({ path, sha256: "1".repeat(64) });
  const verification = {
    conversion_job_id: "conversion-1",
    status: "equivalent",
    removable: true,
    ineligible: null,
    source: [file("/input/sample.bam")],
    outputs: [file("/work/sample.cram")],
    index: file("/work/sample.cram.crai"),
    reference: "/reference/fixture.fa",
    records: 2,
    flag_counts: { 4: 2 },
  };
  const job: FollowUpJob = { id: "verification-1", status: "succeeded", details: { verification } };
  assert.equal(readEvidence(job, "conversion-1")?.source.path, "/input/sample.bam");
  assert.equal(readEvidence(job, "older-conversion"), undefined);
  assert.equal(readEvidence({ ...job, status: "failed" }, "conversion-1"), undefined);
  for (const change of [
    { removable: "true" },
    { index: null },
    { ineligible: "lossy_conversion" },
    { flag_counts: { 4: 1 } },
  ]) {
    assert.equal(
      readEvidence({ ...job, details: { verification: { ...verification, ...change } } }, "conversion-1"),
      undefined
    );
  }
});

test("guided Convert displays a recoverable path only for the matching original and verification", () => {
  const source = "C:\\samples\\fixture.bam";
  const { pattern } = recoveryLocation(source);
  assert.equal(pattern, "C:\\samples\\.wgse-removed-*\\fixture.bam");
  const recovery = "C:\\samples\\.wgse-removed-1234567890abcdef\\fixture.bam";
  const job: FollowUpJob = {
    id: "move-1",
    status: "failed",
    details: {
      removal: { verification_job_id: "verification-1", source: { path: source }, recovery_path: recovery },
    },
  };
  assert.equal(readRecovery(job, "verification-1", source), recovery);
  assert.equal(readRecovery(job, "verification-2", source), undefined);
  assert.equal(readRecovery(job, "verification-1", "C:\\other\\fixture.bam"), undefined);
});

test("guided Convert keeps ambiguous moves visible but unlocks conversion after a definite failure", () => {
  const followUps = new Map<string, FollowUp>([
    ["bam/verify-conversion:convert-1", { state: "finished", job: { id: "verify-1", status: "succeeded" } }],
    ["bam/remove-source:verify-1", { state: "tracking", id: "move-1", unreadable: true }],
  ]);
  assert.equal(keepFollowUpVisible("convert-1", followUps), true);
  followUps.set("bam/remove-source:verify-1", {
    state: "finished",
    job: {
      id: "move-1",
      status: "failed",
      error: "source_removal_failed",
    },
  });
  assert.equal(keepFollowUpVisible("convert-1", followUps), false);
});

test("confirming a move preserves significant spaces and distinguishes file paths with invisible controls", () => {
  assert.equal(visiblePath("/data/Sample  A.bam"), "/data/Sample  A.bam");
  assert.equal(visiblePath("/data/Sample\nA\u202E.bam"), '"/data/Sample\\nA\\u{202e}.bam"');
});

test("submitFollowUp allows a retry after a restart or workspace change but tracks unknown outcomes", async (t) => {
  const previousFetch = globalThis.fetch;
  const previousWindow = globalThis.window;
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { __GFC_API_TOKEN__: "unit-test-token" },
  });
  let responseStatus = 503;
  let responseCode = "job_server_restarting";
  globalThis.fetch = () =>
    Promise.resolve(
      Response.json(
        { error: { code: responseCode, message: "Applying folder permissions; please retry." } },
        { status: responseStatus }
      )
    );
  t.after(() => {
    globalThis.fetch = previousFetch;
    Object.defineProperty(globalThis, "window", { configurable: true, value: previousWindow });
  });

  const verifyRefused = await submitFollowUp(verifyOp, "convert-1", "verify-1");
  assert.deepEqual(verifyRefused, { state: "refused", code: "job_server_restarting" });
  assert.equal(keepFollowUpVisible("convert-1", new Map([["bam/verify-conversion:convert-1", verifyRefused]])), false);
  assert.match(followUpError(verifyOp, verifyRefused.code), /folder changes/i);

  const moveRefused = await submitFollowUp(moveOp, "verify-1", "move-1");
  assert.deepEqual(moveRefused, { state: "refused", code: "job_server_restarting" });
  assert.equal(canRetryMove(moveRefused), true);
  assert.match(followUpError(moveOp, moveRefused.code), /folder changes/i);

  // Unknown 503 errors still fall back to tracking so an admitted job is never resent.
  responseCode = "unexpected_503";
  assert.deepEqual(await submitFollowUp(verifyOp, "convert-1", "verify-2"), { state: "tracking", id: "verify-2" });
  responseStatus = 409;
  responseCode = "workspace_changed";
  const changed = await submitFollowUp(moveOp, "verify-1", "move-2");
  assert.deepEqual(changed, { state: "refused", code: "workspace_changed" });
  assert.equal(canRetryMove(changed), true);
  assert.match(followUpError(moveOp, changed.code), /nothing was started.*try again/i);

  responseCode = "unexpected_409";
  assert.deepEqual(await submitFollowUp(moveOp, "verify-1", "move-3"), { state: "tracking", id: "move-3" });
  assert.equal(canRetryMove({ state: "refused", code: "stopping" }), false);
});
