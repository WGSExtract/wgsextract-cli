import type { OnlineOnlyApproval } from "../jobs/api.ts";
import type { Estimate } from "./api.ts";
import type { Params } from "./schema.ts";

export type CheckTarget = "normal" | "replay";

export interface ToolSubmissionState {
  plan?: Estimate;
  checked?: Params;
  replayPlan?: Estimate;
  pending: string;
  pendingParams?: Params;
  canReplay: boolean;
  job: string;
  dryRunJob: string;
}

export function initialToolSubmissionState(): ToolSubmissionState {
  return { pending: "", canReplay: false, job: "", dryRunJob: "" };
}

export function canReplayPending(
  state: Pick<ToolSubmissionState, "pending" | "pendingParams" | "canReplay">
): state is ToolSubmissionState & { pending: string; pendingParams: Params; canReplay: true } {
  return Boolean(state.pending && state.pendingParams && state.canReplay);
}

export function activeToolPlan(
  state: Pick<ToolSubmissionState, "pending" | "plan" | "replayPlan">
): Estimate | undefined {
  return state.pending ? state.replayPlan : state.plan;
}

export function onlineOnlyApproval(
  state: Pick<ToolSubmissionState, "pending" | "plan" | "replayPlan">,
  onlineOnlyKey: string,
  confirmedKey: string
): OnlineOnlyApproval | undefined {
  if (!onlineOnlyKey || confirmedKey !== onlineOnlyKey) return undefined;
  return { digest: activeToolPlan(state)?.online_only_digest };
}

export function hasUnconfirmedOnlineInput(files: readonly { id: string }[], confirmedKey: string): boolean {
  if (!files.length) return false;
  const confirmed = new Set(confirmedKey.split(",").filter(Boolean));
  return files.some(({ id }) => !confirmed.has(id));
}

export function isReplayBlocked(
  state: Pick<ToolSubmissionState, "replayPlan">,
  checks: { blocked?: string; incomplete?: string; preflightError?: unknown }
): boolean {
  return Boolean(checks.blocked || checks.incomplete || checks.preflightError || !state.replayPlan?.ready);
}

export function buildSubmissionParams(checked: Params, dryRun: boolean): Params {
  return dryRun ? { ...checked, dry_run: true } : checked;
}

export function beginCheck(state: ToolSubmissionState, target: CheckTarget): ToolSubmissionState {
  return {
    ...state,
    plan: undefined,
    checked: undefined,
    ...(target === "replay" ? { replayPlan: undefined } : {}),
  };
}

export function recordCheckResult(
  state: ToolSubmissionState,
  target: CheckTarget,
  params: Params,
  result: Estimate
): ToolSubmissionState {
  if (target === "replay") {
    return {
      ...state,
      plan: undefined,
      checked: undefined,
      replayPlan: result,
    };
  }
  return {
    ...state,
    plan: result,
    checked: result.ready ? params : undefined,
  };
}

export function markSubmissionUncertain(state: ToolSubmissionState, id: string, params: Params): ToolSubmissionState {
  return {
    ...state,
    plan: undefined,
    checked: undefined,
    replayPlan: undefined,
    pending: id,
    pendingParams: params,
    canReplay: false,
  };
}

export function markSubmissionRejected(state: ToolSubmissionState, dryRun: boolean): ToolSubmissionState {
  return dryRun ? state : { ...state, plan: undefined, checked: undefined };
}

export function markLookupFailed(state: ToolSubmissionState, unknownJob: boolean): ToolSubmissionState {
  return {
    ...state,
    canReplay: unknownJob,
    replayPlan: undefined,
  };
}

export function completeSubmission(
  state: ToolSubmissionState,
  id: string,
  dryRun: boolean
): { state: ToolSubmissionState; needsFreshCheck: boolean } {
  const recovered = Boolean(state.pending);
  const next: ToolSubmissionState = {
    ...state,
    pending: "",
    pendingParams: undefined,
    canReplay: false,
    replayPlan: undefined,
    ...(recovered ? { plan: undefined, checked: undefined } : {}),
    ...(dryRun ? { dryRunJob: id } : { job: id }),
  };
  return { state: next, needsFreshCheck: recovered && dryRun };
}

export function clearCheckedState(state: ToolSubmissionState): ToolSubmissionState {
  return {
    ...state,
    plan: undefined,
    checked: undefined,
    replayPlan: undefined,
  };
}

export function invalidateToolCheck(state: ToolSubmissionState): ToolSubmissionState {
  return {
    ...state,
    plan: undefined,
    checked: undefined,
    job: "",
  };
}
