import {
  conversionRequiredCode,
  conversionRequiredStatus,
  destructiveDisabledCode,
  labFileProtectedCode,
} from "../../../app/shared/policy.ts";
import { validPath } from "./convert.ts";
import { readJob, type JobStatus } from "./convert-jobs.ts";
import { request, RequestError, startOperation } from "./operations.ts";

export const verifyOp = "bam/verify-conversion";
export const moveOp = "bam/remove-source";

export function isScopedConversion(params?: Record<string, unknown>) {
  return Boolean(params?.region || params?.gene);
}

export function isWholeAlignmentConversion(op: string, scoped = false, to?: string) {
  return !scoped && op === "reads/convert" && (to === "cram" || to === "bam");
}

function object(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : undefined;
}

function path(value: unknown): string | undefined {
  return typeof value === "string" && validPath(value) ? value : undefined;
}

function identity(value: unknown) {
  const file = object(value);
  const name = path(file?.path);
  const sha256 = file?.sha256;
  return name && typeof sha256 === "string" && /^[a-f0-9]{64}$/.test(sha256) ? { path: name, sha256 } : undefined;
}

function onlyIdentity(value: unknown) {
  return Array.isArray(value) && value.length === 1 ? identity(value[0]) : undefined;
}

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

export function recoveryLocation(source: string) {
  const windows = /^[a-z]:/i.test(source);
  const slash = Math.max(source.lastIndexOf("/"), windows ? source.lastIndexOf("\\") : -1);
  const filename = source.slice(slash + 1);
  const folder = `${source.slice(0, slash + 1)}.wgse-removed-`;
  const tail = `${source[slash]}${filename}`;
  return { folder, tail, pattern: `${folder}*${tail}` };
}

export function visiblePath(value: string) {
  const control = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u;
  if (!control.test(value)) return value;
  return JSON.stringify(value).replace(
    new RegExp(control, "gu"),
    (char) => `\\u{${char.codePointAt(0)?.toString(16)}}`
  );
}

export type FollowUpJob = {
  id: string;
  status: JobStatus;
  error?: string;
  stage?: string;
  fraction?: number;
  details?: Record<string, unknown>;
};

export function readEvidence(job: FollowUpJob | undefined, conversionId: string) {
  if (job?.status !== "succeeded") return;
  const evidence = object(job.details?.verification);
  if (
    evidence?.conversion_job_id !== conversionId ||
    evidence.status !== conversionRequiredStatus() ||
    evidence.removable !== true ||
    evidence.ineligible !== null
  )
    return;
  const source = onlyIdentity(evidence.source);
  const output = onlyIdentity(evidence.outputs);
  const index = identity(evidence.index);
  const reference = path(evidence.reference);
  const records = evidence.records;
  const flags = object(evidence.flag_counts);
  if (
    !source ||
    !output ||
    !index ||
    !reference ||
    !count(records) ||
    !flags ||
    new Set([source.path, output.path, index.path, reference]).size !== 4
  )
    return;
  const flagCounts: [string, number][] = [];
  for (const [flag, amount] of Object.entries(flags)) {
    if (!/^(0|[1-9][0-9]{0,4})$/.test(flag) || Number(flag) > 65535 || !count(amount)) return;
    flagCounts.push([flag, amount]);
  }
  if (flagCounts.reduce((sum, [, amount]) => sum + amount, 0) !== records) return;
  return { source, output, index, reference, records, flagCounts };
}

export function readRecovery(job: FollowUpJob | undefined, verificationId: string, sourcePath: string) {
  const moved = removalSummary(job);
  if (moved?.verificationId === verificationId && moved.source === sourcePath) return moved.recovery;
}

export function removalSummary(job: FollowUpJob | undefined) {
  if (job?.status !== "succeeded" && job?.status !== "failed") return;
  const result = object(job?.details?.removal);
  const verificationId = result?.verification_job_id;
  const source = path(object(result?.source)?.path);
  const recovery = path(result?.recovery_path);
  if (typeof verificationId !== "string" || !/^[a-z0-9-]{1,36}$/.test(verificationId) || !source || !recovery) return;
  const { folder, tail } = recoveryLocation(source);
  if (
    recovery.startsWith(folder) &&
    recovery.endsWith(tail) &&
    /^[a-f0-9]{16}$/.test(recovery.slice(folder.length, -tail.length))
  )
    return { source, recovery, verificationId };
}

export type FollowUpOp = typeof verifyOp | typeof moveOp;
export type FollowUp =
  | { state: "submitting"; id: string }
  | { state: "tracking"; id: string; job?: FollowUpJob; unreadable?: boolean }
  | { state: "finished"; job: FollowUpJob }
  | { state: "refused"; code: string };

export const followUpKey = (op: FollowUpOp, parent: string) => `${op}:${parent}`;

export function knownNoMove(job: FollowUpJob) {
  return (
    job.status === "failed" &&
    job.details?.removal === undefined &&
    ["conversion_changed", "index_mismatch", "source_removal_failed"].includes(job.error ?? "")
  );
}

export function keepFollowUpVisible(conversionId: string, followUps: Map<string, FollowUp>) {
  const verification = followUps.get(followUpKey(verifyOp, conversionId));
  if (verification?.state === "submitting" || verification?.state === "tracking") return true;
  if (verification?.state !== "finished") return false;
  const move = followUps.get(followUpKey(moveOp, verification.job.id));
  return (
    move?.state === "submitting" || move?.state === "tracking" || (move?.state === "finished" && !knownNoMove(move.job))
  );
}

export async function permission(op: FollowUpOp, signal: AbortSignal) {
  try {
    const schema = object(
      await request(`/v1/ops/${op}`, { signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]) })
    );
    if (schema?.op !== op || !object(schema.params)) return "unavailable";
    if (op === verifyOp || schema.destructive_allowed === true) return "allowed";
    return schema.destructive_allowed === false ? "disabled" : "unavailable";
  } catch (error) {
    if (error instanceof RequestError && error.status === 404) return "unavailable";
    if (error instanceof RequestError && error.code === destructiveDisabledCode()) return "disabled";
    return "error";
  }
}

const refusals = new Map([
  [400, ["usage", "confirmation_required"]],
  [403, [destructiveDisabledCode(), labFileProtectedCode(), "path_not_allowed", "bad_host", "bad_origin"]],
  [404, ["unknown_op", "not_found"]],
  [409, [conversionRequiredCode(), "verification_required", "in_use", "workspace_busy", "workspace_changed"]],
  [503, ["busy", "stopping", "job_server_unavailable", "job_server_restarting"]],
]);

const retryableMoveRefusals = new Set([
  "busy",
  "in_use",
  "workspace_busy",
  "workspace_changed",
  "job_server_unavailable",
  "job_server_restarting",
]);

export function canRetryMove(move: FollowUp | undefined): boolean {
  return move?.state === "refused" && retryableMoveRefusals.has(move.code);
}

export async function submitFollowUp(op: FollowUpOp, parent: string, id: string): Promise<FollowUp> {
  try {
    await startOperation(
      op,
      op === verifyOp ? { conversion_job_id: parent } : { verification_job_id: parent, confirmed: true },
      id
    );
  } catch (error) {
    if (error instanceof RequestError && error.code && refusals.get(error.status)?.includes(error.code)) {
      return { state: "refused", code: error.code };
    }
    // The request may already have committed. Only reconcile its original job ID; don't resend it.
  }
  return { state: "tracking", id };
}

export async function readFollowUp(id: string, op: FollowUpOp, signal: AbortSignal): Promise<FollowUpJob> {
  const value = await readJob(id, signal);
  if (value.op !== op) throw new Error("Unexpected job receipt");
  return parseFollowUp(value);
}

export function parseFollowUp(value: Awaited<ReturnType<typeof readJob>>): FollowUpJob {
  const progress = object(value.progress);
  const code = object(value.error)?.code;
  const fraction = progress?.fraction;
  return {
    id: value.id,
    status: value.status,
    error: typeof code === "string" ? code : undefined,
    stage: typeof progress?.stage === "string" ? progress.stage : undefined,
    fraction: typeof fraction === "number" && fraction >= 0 && fraction <= 1 ? fraction : undefined,
    details: object(object(value.result)?.details),
  };
}
