import type { OnlineOnlyApproval } from "../jobs/api.ts";
import { ApiError, type Estimate } from "./api.ts";
import { formText } from "./form-text.ts";
import {
  coveringOnlineOnlyConfirmation,
  type OnlineOnlyConfirmation,
  type OnlineOnlyTarget,
} from "./offline-preflight.ts";
import type { Params } from "./schema.ts";

export type CheckTarget = "normal" | "replay";
export type ToolSubmissionPhase = "idle" | "starting" | "recovering";
export type LaunchErrorKind = "online_only" | "rejected" | "uncertain";

export interface OnlineNoticesHandle {
  confirmOrRun: (action: () => void) => void;
  confirmAgain: (action: () => void) => void;
}

export interface OnlineOnlyState {
  key: string;
  needsConfirm: boolean;
  approval?: OnlineOnlyApproval;
}

export interface OnlineOnlyRetryOptions {
  resetPhase: () => void;
  recheck: () => Promise<boolean>;
  flush: () => Promise<void>;
  confirmAgain: (action: () => void) => void;
  retry: () => Promise<void>;
}

export interface ToolActionStatusContext {
  phase: ToolSubmissionPhase;
  checking: boolean;
  blocked?: string;
  preflightError?: unknown;
  plan?: Estimate;
  message?: string;
  incomplete?: string;
}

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

/** Approves the active normal or replay plan only with the digest the person confirmed (#2411). */
export function onlineOnlyApproval(
  state: Pick<ToolSubmissionState, "pending" | "plan" | "replayPlan">,
  files: readonly Pick<OnlineOnlyTarget, "id">[],
  confirmed: OnlineOnlyConfirmation | undefined
): OnlineOnlyApproval | undefined {
  const covering = coveringOnlineOnlyConfirmation(files, activeToolPlan(state), confirmed);
  return covering && { digest: covering.digest };
}

export function onlineOnlyState(
  state: Pick<ToolSubmissionState, "pending" | "plan" | "replayPlan">,
  files: readonly Pick<OnlineOnlyTarget, "id">[],
  confirmed: OnlineOnlyConfirmation | undefined
): OnlineOnlyState {
  const key = files.map(({ id }) => id).join(",");
  const approval = onlineOnlyApproval(state, files, confirmed);
  return { key, needsConfirm: Boolean(key) && !approval, approval };
}

export function isOnlineOnlyError(error: unknown): boolean {
  return error instanceof ApiError && error.code === "file_online_only";
}

export function classifyLaunchError(error: unknown, canRecheckOnlineOnly = true): LaunchErrorKind {
  if (isOnlineOnlyError(error) && canRecheckOnlineOnly) return "online_only";
  if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") return "rejected";
  return "uncertain";
}

export async function retryAfterOnlineOnlyChange(options: OnlineOnlyRetryOptions): Promise<boolean> {
  // The online-only files changed after they were approved: check again and show the new list.
  options.resetPhase();
  if (!(await options.recheck())) return false;
  await options.flush();
  options.confirmAgain(() => void options.retry());
  return true;
}

export function createOnlineOnlyRetry(
  resetPhase: () => void,
  flush: () => Promise<void>,
  getNotices: () => OnlineNoticesHandle | undefined
): (recheck: () => Promise<boolean>, retry: () => Promise<void>) => Promise<boolean> {
  return (recheck, retry) =>
    retryAfterOnlineOnlyChange({
      resetPhase,
      recheck,
      flush,
      confirmAgain: (next) => getNotices()?.confirmAgain(next),
      retry,
    });
}

export function shouldFocusPreflight(
  state: Pick<ToolSubmissionState, "replayPlan">,
  target: CheckTarget,
  manual: boolean
): boolean {
  return manual && (target !== "replay" || !state.replayPlan?.ready);
}

export function toolActionStatus(ctx: ToolActionStatusContext): string {
  if (ctx.phase === "starting") return formText.starting;
  if (ctx.checking) return formText.checking;
  if (ctx.blocked || ctx.preflightError || (ctx.plan && !ctx.plan.ready) || (ctx.message && !ctx.incomplete)) {
    return formText.blocked;
  }
  if (ctx.plan?.ready) return formText.ready;
  if (ctx.incomplete) return formText.incomplete;
  return formText.readyToCheck;
}

export function hasUnconfirmedOnlineInput(
  files: readonly Pick<OnlineOnlyTarget, "id">[],
  confirmed: OnlineOnlyConfirmation | undefined
): boolean {
  if (!files.length) return false;
  const confirmedIds = new Set(confirmed?.files.split(",").filter(Boolean));
  return files.some(({ id }) => !confirmedIds.has(id));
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
