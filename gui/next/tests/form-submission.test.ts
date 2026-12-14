import assert from "node:assert/strict";
import test from "node:test";
import { get } from "svelte/store";
import { moveOp, submitFollowUp, verifyOp } from "../src/guided/verification.ts";
import { holdLocalWork, localWorkBusy } from "../src/settings/local-work.ts";
import { ApiError, type Estimate } from "../src/tools/api.ts";
import { formText } from "../src/tools/form-text.ts";
import {
  activeToolPlan,
  beginCheck,
  buildSubmissionParams,
  canReplayPending,
  classifyLaunchError,
  clearCheckedState,
  completeSubmission,
  createOnlineOnlyRetry,
  hasUnconfirmedOnlineInput,
  initialToolSubmissionState,
  invalidateToolCheck,
  isOnlineOnlyError,
  isReplayBlocked,
  markLookupFailed,
  markSubmissionRejected,
  markSubmissionUncertain,
  onlineOnlyApproval,
  onlineOnlyState,
  recordCheckResult,
  retryAfterOnlineOnlyChange,
  shouldFocusPreflight,
  toolActionStatus,
  type OnlineNoticesHandle,
} from "../src/tools/form-submission.ts";
import { onlineOnlyConfirmation, type OnlineOnlyConfirmation } from "../src/tools/offline-preflight.ts";
import { expectFulfilled, expectRejected, exploreSchedules, installDesktopGlobals } from "./schedule.ts";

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

test("#2376 + #2375: online-only approval digest tracks active normal vs replay plan across dry-run recovery and Start", () => {
  const normalParams = { vcf_input: "/fixture/calls.vcf.gz", annotations: "clinvar,revel,gtex" };
  const digestA = "a".repeat(64);
  const digestB = "b".repeat(64);
  const digestC = "c".repeat(64);
  const filesA = [{ id: "file-vcf" }];
  const filesAB = [...filesA, { id: "path:/fixture/calls.vcf.gz.tbi" }];

  let state = recordCheckResult(beginCheck(initialToolSubmissionState(), "normal"), "normal", normalParams, {
    ...readyEstimate,
    online_only_digest: digestA,
  });
  const confirmedA = onlineOnlyConfirmation(filesA, activeToolPlan(state));
  assert.equal(onlineOnlyApproval(state, filesA, undefined), undefined);
  assert.deepEqual(onlineOnlyApproval(state, filesA, confirmedA), { digest: digestA });

  // Uncertain dry run clears the normal plan; replay readiness supplies the replay digest without setting checked.
  const dryRunParams = buildSubmissionParams(normalParams, true);
  state = markSubmissionUncertain(state, "job-dry-online", dryRunParams);
  assert.deepEqual(onlineOnlyApproval(state, filesA, confirmedA), { digest: undefined });

  state = markLookupFailed(state, true);
  state = recordCheckResult(beginCheck(state, "replay"), "replay", dryRunParams, {
    ...readyEstimate,
    online_only_digest: digestB,
  });
  assert.equal(state.checked, undefined);
  assert.equal(onlineOnlyApproval(state, filesAB, confirmedA), undefined);
  const confirmedAB = onlineOnlyConfirmation(filesAB, activeToolPlan(state));
  assert.deepEqual(onlineOnlyApproval(state, filesAB, confirmedAB), { digest: digestB });

  // Completing the recovered dry run clears replayPlan; already-confirmed library files do not block the fresh check.
  const completed = completeSubmission(state, "job-dry-online", true);
  state = completed.state;
  assert.equal(completed.needsFreshCheck, true);
  assert.equal(hasUnconfirmedOnlineInput(filesA, confirmedAB), false);
  assert.equal(hasUnconfirmedOnlineInput([...filesA, { id: "file-new" }], confirmedAB), true);
  assert.equal(hasUnconfirmedOnlineInput([], undefined), false);

  // Fresh normal check populates the normal plan digest used when Start submits the real job.
  state = recordCheckResult(beginCheck(state, "normal"), "normal", normalParams, {
    ...readyEstimate,
    online_only_digest: digestC,
  });
  assert.deepEqual(state.checked, normalParams);
  // No unconfirmed reference: the replay confirmation carries forward to the fresh normal digest (#2411).
  assert.deepEqual(onlineOnlyApproval(state, filesAB, confirmedAB), { digest: digestC });
});

test("#2376: onlineOnlyState derives key, confirmation requirement, and active plan digest", () => {
  const normalParams = { input: "/fixture/sample.bam" };
  const digest = "d".repeat(64);
  const files = [{ id: "file-1" }, { id: "file-2" }];
  const state = recordCheckResult(beginCheck(initialToolSubmissionState(), "normal"), "normal", normalParams, {
    ...readyEstimate,
    online_only_digest: digest,
  });

  assert.deepEqual(onlineOnlyState(state, [], undefined), {
    key: "",
    needsConfirm: false,
    approval: undefined,
  });
  assert.deepEqual(onlineOnlyState(state, files, { files: "file-1" }), {
    key: "file-1,file-2",
    needsConfirm: true,
    approval: undefined,
  });
  assert.deepEqual(onlineOnlyState(state, files, { files: "file-1,file-2" }), {
    key: "file-1,file-2",
    needsConfirm: false,
    approval: { digest },
  });
});

test("#2411: replay recovery asks again when its check names a different unconfirmed reference set", () => {
  const params = { input: "/fixture/sample.bam" };
  const files = [{ id: "file-bam" }];
  const normal = { ...readyEstimate, online_only_digest: "a".repeat(64), online_only_references: ["one.json"] };
  let state = recordCheckResult(beginCheck(initialToolSubmissionState(), "normal"), "normal", params, normal);
  const confirmed = onlineOnlyConfirmation(files, activeToolPlan(state));
  assert.deepEqual(onlineOnlyState(state, files, confirmed).approval, { digest: normal.online_only_digest });

  // The Start outcome was uncertain; the replay check finds another reference behind the same files.
  state = markLookupFailed(markSubmissionUncertain(state, "job-uncertain", params), true);
  const replay = {
    ...readyEstimate,
    online_only_digest: "b".repeat(64),
    online_only_references: ["one.json", "two.json"],
  };
  state = recordCheckResult(beginCheck(state, "replay"), "replay", params, replay);
  assert.deepEqual(onlineOnlyState(state, files, confirmed), {
    key: "file-bam",
    needsConfirm: true,
    approval: undefined,
  });

  // Confirming the replay's list sends the replay digest, never the earlier one.
  const reconfirmed = onlineOnlyConfirmation(files, activeToolPlan(state));
  assert.deepEqual(onlineOnlyState(state, files, reconfirmed).approval, { digest: replay.online_only_digest });
});

test("#2376: launch error classification separates online-only drift, 4xx rejections, and uncertain outcomes", () => {
  const onlineOnlyErr = new ApiError(409, "file_online_only", "Online-only list changed");
  const badRequestErr = new ApiError(400, "invalid_params", "Bad parameter");
  const duplicateIdErr = new ApiError(409, "job_id_in_use", "Job ID already in use");
  const serverErr = new ApiError(503, "server_error", "Unavailable");
  const networkErr = new Error("Connection reset");

  assert.equal(isOnlineOnlyError(onlineOnlyErr), true);
  assert.equal(isOnlineOnlyError(badRequestErr), false);
  assert.equal(isOnlineOnlyError(networkErr), false);

  assert.equal(classifyLaunchError(onlineOnlyErr, true), "online_only");
  assert.equal(classifyLaunchError(onlineOnlyErr, false), "rejected");
  assert.equal(classifyLaunchError(badRequestErr, true), "rejected");
  assert.equal(classifyLaunchError(duplicateIdErr, true), "uncertain");
  assert.equal(classifyLaunchError(serverErr, true), "uncertain");
  assert.equal(classifyLaunchError(networkErr, true), "uncertain");
});

test("#2376: retryAfterOnlineOnlyChange and createOnlineOnlyRetry recheck before asking to confirm again", async () => {
  const events: string[] = [];
  let retryAction: (() => void) | undefined;
  let notices: OnlineNoticesHandle | undefined;
  const retryOnlineOnly = createOnlineOnlyRetry(
    () => events.push("resetPhase"),
    () => {
      events.push("flush");
      notices = {
        confirmOrRun: () => events.push("confirmOrRun"),
        confirmAgain: (action) => {
          events.push("confirmAgain");
          retryAction = action;
        },
      };
      return Promise.resolve();
    },
    () => notices
  );

  // Failed recheck resets phase and stops without flushing or re-prompting.
  const failed = await retryAfterOnlineOnlyChange({
    resetPhase: () => events.push("resetPhase:fail"),
    recheck: () => {
      events.push("recheck:fail");
      return Promise.resolve(false);
    },
    flush: () => {
      events.push("flush:fail");
      return Promise.resolve();
    },
    confirmAgain: () => {
      events.push("confirmAgain:fail");
    },
    retry: () => {
      events.push("retry:fail");
      return Promise.resolve();
    },
  });
  assert.equal(failed, false);
  assert.deepEqual(events, ["resetPhase:fail", "recheck:fail"]);

  // Passing recheck resets phase, flushes UI state, reads the latest notices handle, and wires retry.
  events.length = 0;
  const succeeded = await retryOnlineOnly(
    () => {
      events.push("recheck");
      return Promise.resolve(true);
    },
    () => {
      events.push("retry");
      return Promise.resolve();
    }
  );
  assert.equal(succeeded, true);
  assert.deepEqual(events, ["resetPhase", "recheck", "flush", "confirmAgain"]);
  assert.ok(retryAction);
  retryAction();
  assert.deepEqual(events, ["resetPhase", "recheck", "flush", "confirmAgain", "retry"]);
});

test("#2376: shouldFocusPreflight and toolActionStatus reflect check, recovery, and readiness states", () => {
  const base = initialToolSubmissionState();
  const readyReplay = recordCheckResult(base, "replay", { input: "/a.bam" }, readyEstimate);
  const blockedReplay = recordCheckResult(base, "replay", { input: "/a.bam" }, blockedEstimate);

  assert.equal(shouldFocusPreflight(base, "normal", false), false);
  assert.equal(shouldFocusPreflight(base, "normal", true), true);
  assert.equal(shouldFocusPreflight(readyReplay, "replay", true), false);
  assert.equal(shouldFocusPreflight(blockedReplay, "replay", true), true);
  assert.equal(shouldFocusPreflight(blockedReplay, "replay", false), false);

  assert.equal(toolActionStatus({ phase: "starting", checking: true }), formText.starting);
  assert.equal(toolActionStatus({ phase: "idle", checking: true }), formText.checking);
  assert.equal(toolActionStatus({ phase: "idle", checking: false, blocked: "Needs Y chromosome" }), formText.blocked);
  assert.equal(
    toolActionStatus({ phase: "idle", checking: false, preflightError: new Error("err") }),
    formText.blocked
  );
  assert.equal(toolActionStatus({ phase: "idle", checking: false, plan: blockedEstimate }), formText.blocked);
  assert.equal(toolActionStatus({ phase: "idle", checking: false, message: "Server error" }), formText.blocked);
  assert.equal(toolActionStatus({ phase: "idle", checking: false, plan: readyEstimate }), formText.ready);
  assert.equal(
    toolActionStatus({ phase: "idle", checking: false, message: "Check fields", incomplete: "Missing input" }),
    formText.incomplete
  );
  assert.equal(toolActionStatus({ phase: "idle", checking: false }), formText.readyToCheck);
});

test("#2376/#2411: retryAfterOnlineOnlyChange and dry-run replay recovery preserve digest binding and keep dry_run out of checked across interleavings", async () => {
  const normalParams = { vcf_input: "/fixture/calls.vcf.gz" };
  const dryRunParams = buildSubmissionParams(normalParams, true);
  const files = [{ id: "file-vcf" }];
  const digestA = "a".repeat(64);
  const digestB = "b".repeat(64);
  const planWithRefA: Estimate = {
    ...readyEstimate,
    online_only_digest: digestA,
    online_only_references: ["manifest.json"],
  };
  const planWithRefB: Estimate = {
    ...readyEstimate,
    online_only_digest: digestB,
    online_only_references: ["manifest.json"],
  };

  const schedules = await exploreSchedules(({ hold }) => {
    let state = markLookupFailed(
      markSubmissionUncertain(
        recordCheckResult(beginCheck(initialToolSubmissionState(), "normal"), "normal", normalParams, planWithRefA),
        "job-dry-race",
        dryRunParams
      ),
      true
    );
    const confirmed: OnlineOnlyConfirmation = onlineOnlyConfirmation(files, planWithRefA);
    let phase: "idle" | "starting" = "starting";
    let invalidatedByEdit = false;
    let confirmAgainCalls = 0;
    let retried = 0;
    let dryRunLeakedIntoChecked = false;
    let staleApprovalAccepted = false;

    const assertStateInvariants = () => {
      if (state.checked && "dry_run" in state.checked) dryRunLeakedIntoChecked = true;
      const activePlan = activeToolPlan(state);
      if (activePlan?.online_only_digest === digestB) {
        const derived = onlineOnlyState(state, files, confirmed);
        if (!derived.needsConfirm || derived.approval !== undefined) staleApprovalAccepted = true;
      }
    };

    return {
      operations: {
        onlineOnlyRetry: () =>
          retryAfterOnlineOnlyChange({
            resetPhase: () => {
              phase = "idle";
            },
            recheck: async () => {
              state = beginCheck(state, "replay");
              await hold("recheck:reply");
              if (invalidatedByEdit) return false;
              state = recordCheckResult(state, "replay", dryRunParams, planWithRefB);
              assertStateInvariants();
              return true;
            },
            flush: async () => {
              await hold("flush:tick");
            },
            confirmAgain: (action) => {
              confirmAgainCalls += 1;
              assertStateInvariants();
              // Re-confirming only fires when recheck succeeded and approval is required for digestB.
              if (!invalidatedByEdit && onlineOnlyState(state, files, confirmed).needsConfirm) {
                action();
              }
            },
            retry: () => {
              retried += 1;
              const completed = completeSubmission(state, "job-dry-race", true);
              state = completed.state;
              assert.equal(completed.needsFreshCheck, true);
              assertStateInvariants();
              return Promise.resolve();
            },
          }),
        editInput: () => {
          invalidatedByEdit = true;
          state = clearCheckedState(state);
          assertStateInvariants();
        },
      },
      check(outcomes) {
        const retriedOk = expectFulfilled(outcomes.onlineOnlyRetry);
        assert.equal(phase, "idle");
        assert.equal(dryRunLeakedIntoChecked, false, "dry_run: true must never leak into checked");
        assert.equal(staleApprovalAccepted, false, "digestA must never approve swapped digestB reference set");
        if (!retriedOk) {
          assert.equal(confirmAgainCalls, 0, "failed/superseded recheck must not prompt confirmAgain");
          assert.equal(retried, 0, "failed/superseded recheck must not retry");
        }
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2254: holdLocalWork refcounting and submitFollowUp pre-admission refusal vs uncertain tracking hold across all interleavings", async (t) => {
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 500 }));
  installDesktopGlobals(t, () => fetchImpl);
  let observedSettleWhileBusy = false;

  const schedules = await exploreSchedules(({ hold }) => {
    let activeCount = 0;
    let busyMismatch = false;
    const checkBusy = () => {
      if (get(localWorkBusy) !== activeCount > 0) busyMismatch = true;
    };
    const runHeld = async <T>(fn: () => Promise<T>): Promise<T> => {
      try {
        return await holdLocalWork(async () => {
          activeCount += 1;
          checkBusy();
          try {
            return await fn();
          } finally {
            activeCount -= 1;
          }
        });
      } finally {
        // Sample AFTER holdLocalWork's own finally updates localWorkBusy so a boolean-clear bug fails immediately.
        if (activeCount > 0) observedSettleWhileBusy = true;
        checkBusy();
      }
    };

    fetchImpl = async (_input, init) => {
      const headers = new Headers(init?.headers);
      const id = headers.get("X-WGSE-Job-ID") ?? "unknown";
      await hold(`followup:${id}`);
      if (id === "verify-restart") {
        return new Response(JSON.stringify({ error: { code: "job_server_restarting" } }), {
          status: 503,
          headers: { "content-type": "application/json" },
        });
      }
      if (id === "move-uncertain") {
        return new Response("bad gateway", { status: 502 });
      }
      return new Response(JSON.stringify({ id }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    };

    return {
      operations: {
        work1: () => runHeld(() => submitFollowUp(verifyOp, "conv-1", "verify-restart")),
        work2: () =>
          runHeld(async () => {
            const res = await submitFollowUp(moveOp, "verify-ok", "move-uncertain");
            throw Object.assign(new Error("downstream-fail"), { followUp: res });
          }),
        work3: () => runHeld(() => submitFollowUp(verifyOp, "conv-1", "verify-ok")),
      },
      check(outcomes) {
        assert.equal(busyMismatch, false, "localWorkBusy must stay true while any overlapping work remains held");
        assert.equal(get(localWorkBusy), false, "localWorkBusy must return to false after all work settles or rejects");
        assert.deepEqual(expectFulfilled(outcomes.work1), { state: "refused", code: "job_server_restarting" });
        const reason = expectRejected(outcomes.work2);
        const followUp = (reason as { followUp?: unknown }).followUp;
        assert.deepEqual(followUp, { state: "tracking", id: "move-uncertain" });
        assert.deepEqual(expectFulfilled(outcomes.work3), { state: "tracking", id: "verify-ok" });
      },
    };
  });
  assert.ok(schedules > 1);
  assert.equal(
    observedSettleWhileBusy,
    true,
    "must verify localWorkBusy stays true after one operation settles while another is still held"
  );
});
