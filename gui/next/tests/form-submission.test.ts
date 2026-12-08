import assert from "node:assert/strict";
import test from "node:test";
import type { Estimate } from "../src/tools/api.ts";
import {
  activeToolPlan,
  beginCheck,
  buildSubmissionParams,
  canReplayPending,
  clearCheckedState,
  completeSubmission,
  initialToolSubmissionState,
  invalidateToolCheck,
  isReplayBlocked,
  markLookupFailed,
  markSubmissionRejected,
  markSubmissionUncertain,
  recordCheckResult,
} from "../src/tools/form-submission.ts";

const readyEstimate: Estimate = {
  ready: true,
  steps: [],
  diagnostics: [],
  output_bytes: null,
  temp_bytes: null,
  memory_bytes: null,
  download_bytes: null,
  uncertainty: [],
};
const blockedEstimate: Estimate = {
  ready: false,
  steps: [],
  diagnostics: [{ code: "disk_low", severity: "error", message: "Not enough free disk space." }],
  output_bytes: null,
  temp_bytes: null,
  memory_bytes: null,
  download_bytes: null,
  uncertainty: [],
};

test("#2376: recovering an uncertain dry run keeps dry_run out of checked and requires a fresh normal check before Start", () => {
  const normalParams = { vcf_input: "/fixture/calls.vcf.gz", annotations: "clinvar,revel,gtex" };
  let state = initialToolSubmissionState();

  // Normal check populates normal submission state without dry_run.
  state = beginCheck(state, "normal");
  state = recordCheckResult(state, "normal", normalParams, readyEstimate);
  assert.deepEqual(state.checked, normalParams);
  assert.equal(activeToolPlan(state), readyEstimate);

  // Dry run adds dry_run: true without mutating checked, then becomes uncertain.
  const dryRunParams = buildSubmissionParams(normalParams, true);
  assert.deepEqual(dryRunParams, { ...normalParams, dry_run: true });
  assert.equal("dry_run" in normalParams, false);

  state = markSubmissionUncertain(state, "job-dry-1", dryRunParams);
  assert.equal(state.pending, "job-dry-1");
  assert.deepEqual(state.pendingParams, dryRunParams);
  assert.equal(state.checked, undefined);
  assert.equal(state.plan, undefined);
  assert.equal(canReplayPending(state), false);
  assert.equal(isReplayBlocked(state, {}), true);

  // unknown_job enables replay; replay readiness check writes only replayPlan, never checked or plan.
  state = markLookupFailed(state, true);
  assert.equal(canReplayPending(state), true);
  state = beginCheck(state, "replay");
  state = recordCheckResult(state, "replay", dryRunParams, readyEstimate);
  assert.equal(state.checked, undefined);
  assert.equal(state.plan, undefined);
  assert.equal(state.replayPlan, readyEstimate);
  assert.equal(activeToolPlan(state), readyEstimate);
  assert.equal(isReplayBlocked(state, {}), false);

  // Replay succeeds with the saved job ID: clears recovery state and requires a fresh normal check.
  const completed = completeSubmission(state, "job-dry-1", true);
  state = completed.state;
  assert.equal(completed.needsFreshCheck, true);
  assert.equal(state.pending, "");
  assert.equal(state.pendingParams, undefined);
  assert.equal(state.canReplay, false);
  assert.equal(state.replayPlan, undefined);
  assert.equal(state.checked, undefined);
  assert.equal(state.plan, undefined);
  assert.equal(state.dryRunJob, "job-dry-1");
  assert.equal(state.job, "");

  // If the fresh normal check fails readiness, Start remains blocked (checked stays undefined).
  state = beginCheck(state, "normal");
  state = recordCheckResult(state, "normal", normalParams, blockedEstimate);
  assert.equal(state.checked, undefined);
  assert.equal(state.plan, blockedEstimate);

  // Once a fresh normal check succeeds, Start submits the real job without dry_run.
  state = beginCheck(state, "normal");
  state = recordCheckResult(state, "normal", normalParams, readyEstimate);
  assert.deepEqual(state.checked, normalParams);
  const realParams = buildSubmissionParams(state.checked, false);
  assert.deepEqual(realParams, normalParams);
  assert.equal("dry_run" in realParams, false);
});

test("#2376: lookup recovery of an uncertain dry run also requires a fresh normal check while normal dry runs keep checked", () => {
  const normalParams = { input: "/fixture/sample.bam" };

  // Non-uncertain dry run preserves normal checked state.
  let normal = recordCheckResult(
    beginCheck(initialToolSubmissionState(), "normal"),
    "normal",
    normalParams,
    readyEstimate
  );
  const directDryRun = completeSubmission(normal, "job-dry-direct", true);
  assert.equal(directDryRun.needsFreshCheck, false);
  assert.deepEqual(directDryRun.state.checked, normalParams);
  assert.equal(directDryRun.state.plan, readyEstimate);
  assert.equal(directDryRun.state.dryRunJob, "job-dry-direct");

  // Uncertain dry run recovered directly via lookupJob requires a fresh normal check.
  normal = markSubmissionUncertain(normal, "job-dry-lookup", buildSubmissionParams(normalParams, true));
  const recoveredLookup = completeSubmission(normal, "job-dry-lookup", true);
  assert.equal(recoveredLookup.needsFreshCheck, true);
  assert.equal(recoveredLookup.state.checked, undefined);
  assert.equal(recoveredLookup.state.plan, undefined);
  assert.equal(recoveredLookup.state.dryRunJob, "job-dry-lookup");
});

test("#2376: recovered real jobs, 4xx rejections, and invalidation keep normal and replay state consistent", () => {
  const normalParams = { input: "/fixture/sample.bam" };
  let state = recordCheckResult(
    beginCheck(initialToolSubmissionState(), "normal"),
    "normal",
    normalParams,
    readyEstimate
  );

  // 4xx on dry run keeps normal checked state; 4xx on real run clears it.
  assert.deepEqual(markSubmissionRejected(state, true).checked, normalParams);
  assert.equal(markSubmissionRejected(state, false).checked, undefined);
  assert.equal(markSubmissionRejected(state, false).plan, undefined);

  // Recovered real job clears normal checked state and does not trigger an automatic form check while job is shown.
  state = markSubmissionUncertain(state, "job-real-1", normalParams);
  state = markLookupFailed(state, true);
  state = recordCheckResult(beginCheck(state, "replay"), "replay", normalParams, blockedEstimate);
  assert.equal(isReplayBlocked(state, {}), true);
  state = recordCheckResult(beginCheck(state, "replay"), "replay", normalParams, readyEstimate);
  assert.equal(isReplayBlocked(state, { incomplete: "Needs AADR 2M" }), true);
  assert.equal(isReplayBlocked(state, {}), false);

  const recoveredReal = completeSubmission(state, "job-real-1", false);
  assert.equal(recoveredReal.needsFreshCheck, false);
  assert.equal(recoveredReal.state.job, "job-real-1");
  assert.equal(recoveredReal.state.checked, undefined);
  assert.equal(recoveredReal.state.plan, undefined);
  assert.equal(recoveredReal.state.replayPlan, undefined);

  const cleared = clearCheckedState(
    recordCheckResult(initialToolSubmissionState(), "normal", normalParams, readyEstimate)
  );
  assert.equal(cleared.checked, undefined);
  assert.equal(cleared.plan, undefined);

  const invalidated = invalidateToolCheck({ ...recoveredReal.state, checked: normalParams, plan: readyEstimate });
  assert.equal(invalidated.job, "");
  assert.equal(invalidated.checked, undefined);
  assert.equal(invalidated.plan, undefined);
});
