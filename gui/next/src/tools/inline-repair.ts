import { JobRequestError, type Job, type JobsApi, type OnlineOnlyApproval } from "../jobs/api.ts";
import type { SubmissionOrigin } from "../jobs/origin.ts";
import { formatList, message } from "../locale.ts";
import type { RepairHint } from "../repair.ts";
import { text } from "../strings.ts";
import { ApiError, lookupJob, start, type Estimate, type ToolJob } from "./api.ts";
import { isTerminalDownloadStatus } from "./public-data.ts";

const INLINE_REPAIR_OPS = new Set<RepairHint["op"]>([
  "reads/index",
  "vcf/index",
  "reads/sort",
  "vcf/sort",
  "vcf/compress",
  "ref/index",
]);

/** Repairs that update sidecars beside the same input path, so retrying the original input is valid. */
const IN_PLACE_REPAIR_OPS = new Set<RepairHint["op"]>(["reads/index", "vcf/index", "ref/index"]);

export function canInlineRepair(repair: RepairHint | undefined, fromOp = ""): repair is RepairHint {
  return Boolean(repair && !repair.requires_consent && repair.op !== fromOp && INLINE_REPAIR_OPS.has(repair.op));
}

export function isInPlaceRepair(repair: RepairHint): boolean {
  return IN_PLACE_REPAIR_OPS.has(repair.op);
}

export function repairKey(repair: RepairHint): string {
  const sortedParams = Object.fromEntries(
    Object.keys(repair.params)
      .sort()
      .map((key) => [key, repair.params[key]])
  );
  return JSON.stringify({ op: repair.op, path: repair.path, params: sortedParams });
}

export type ActiveRepairState = "submitting" | "running" | "uncertain";

export interface ActiveRepairRecord {
  id: string;
  state: ActiveRepairState;
}

export type RepairStartOutcome =
  { kind: "started"; id: string } | { kind: "uncertain"; id: string } | { kind: "refused"; error: unknown };

// Active repair jobs keyed by canonical op + params so a focus-driven remount
// or file/person switch re-attaches to the reserved job instead of submitting a duplicate.
const activeRepairs = new Map<string, ActiveRepairRecord>();
const inflightRepairs = new Map<string, Promise<RepairStartOutcome>>();

export function activeRepair(key: string): ActiveRepairRecord | undefined {
  return activeRepairs.get(key);
}

export function inflightRepair(key: string): Promise<RepairStartOutcome> | undefined {
  return inflightRepairs.get(key);
}

export function reserveActiveRepair(key: string, id: string): void {
  activeRepairs.set(key, { id, state: "submitting" });
}

export function rememberActiveRepair(key: string, id: string, uncertain = false): void {
  activeRepairs.set(key, { id, state: uncertain ? "uncertain" : "running" });
}

export function forgetActiveRepair(key: string, id: string): void {
  if (activeRepairs.get(key)?.id === id) activeRepairs.delete(key);
}

export interface RepairOnlineOnly {
  name: string;
  references: string[];
  digest?: string;
  changed?: boolean;
}

export function isOnlineOnlyRefusal(error: unknown): error is ApiError {
  if (!(error instanceof ApiError) || error.status !== 409) return false;
  return error.code === "file_online_only" || (error.code === "reference_unconfirmed" && Boolean(error.onlineOnly));
}

export function repairOnlineOnlyFromEstimate(
  plan: Pick<Estimate, "diagnostics" | "online_only_digest" | "online_only_references">,
  fallbackName: string,
  changed = false
): RepairOnlineOnly | undefined {
  const issues = plan.diagnostics.filter((item) => item.code === "input_online_only");
  const references = plan.online_only_references ?? [];
  if (!issues.length && !(plan.online_only_digest && references.length)) return undefined;
  const names = [
    ...new Set(
      issues.map((issue) => (issue.path ? issue.path.split(/[/\\]/).at(-1) || issue.path : "")).filter(Boolean)
    ),
  ];
  return {
    name: names.length ? formatList(names) : fallbackName,
    references: [...references],
    digest: plan.online_only_digest,
    ...(changed ? { changed: true } : {}),
  };
}

/** Reserve the repair job ID before POST and reconcile its receipt independently
 *  of component unmount so switching away and back never starts a duplicate job. */
export function submitRepairOnce(
  key: string,
  repair: RepairHint,
  id: string,
  origin: SubmissionOrigin,
  onlineOnly?: OnlineOnlyApproval
): Promise<RepairStartOutcome> {
  const existing = inflightRepairs.get(key);
  if (existing) return existing;
  const active = activeRepairs.get(key);
  if (active) {
    return Promise.resolve(
      active.state === "uncertain"
        ? { kind: "uncertain" as const, id: active.id }
        : { kind: "started" as const, id: active.id }
    );
  }

  reserveActiveRepair(key, id);
  const promise: Promise<RepairStartOutcome> = (async () => {
    try {
      const receipt = await start(repair.op, repair.params, id, AbortSignal.timeout(30_000), origin, onlineOnly);
      const startedId = receipt?.id || id;
      rememberActiveRepair(key, startedId, false);
      return { kind: "started" as const, id: startedId };
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
        forgetActiveRepair(key, id);
        return { kind: "refused" as const, error };
      }
      // Fresh timeout independent of estimate and component lifecycle.
      const found = await lookupJob(id, AbortSignal.timeout(10_000)).catch(() => undefined);
      if (found?.op === repair.op) {
        rememberActiveRepair(key, id, false);
        return { kind: "started" as const, id };
      }
      rememberActiveRepair(key, id, true);
      return { kind: "uncertain" as const, id };
    }
  })().finally(() => {
    if (inflightRepairs.get(key) === promise) inflightRepairs.delete(key);
  });

  inflightRepairs.set(key, promise);
  return promise;
}

export function isVerifyIndexRepair(repair: RepairHint): boolean {
  return (repair.op === "reads/index" || repair.op === "vcf/index") && repair.params.verify === true;
}

export function verifyRepairFor(repair: RepairHint, code?: string): RepairHint | undefined {
  if (code !== "index_stale" || isVerifyIndexRepair(repair)) return undefined;
  if (repair.op !== "reads/index" && repair.op !== "vcf/index") return undefined;
  return { ...repair, params: { ...repair.params, verify: true } };
}

export function inlineRepairQueuedMessage(repair: RepairHint): string {
  if (isVerifyIndexRepair(repair)) return message("next.library.repair.verifyQueued");
  if (repair.op === "reads/index" || repair.op === "vcf/index") return text.indexSubmitted;
  if (repair.op === "vcf/sort") return message("next.library.repair.sortQueued");
  if (repair.op === "vcf/compress") return message("next.library.repair.copyQueued");
  return message("next.library.repair.runQueued");
}

export function inlineRepairLabel(repair: RepairHint, code?: string): string {
  if (isVerifyIndexRepair(repair)) return message("next.library.repair.verifyRun");
  if (repair.op === "reads/index" || repair.op === "vcf/index") {
    if (code === "index_stale" || code === "index_mismatch") return message("next.library.repair.rebuildRun");
    return repair.op === "vcf/index"
      ? message("next.data.run.vcf-index.action")
      : message("next.data.catalog.index-bam-or-cram");
  }
  if (repair.op === "reads/sort") return message("next.data.catalog.coordinate-sort-and-index");
  if (repair.op === "vcf/sort") return message("next.library.repair.queueSort");
  if (repair.op === "vcf/compress") return message("next.data.catalog.compress-vcf-with-bgzf");
  if (repair.op === "ref/index") return message("next.data.catalog.index-reference-fasta");
  return message("next.shell.reviewFix");
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    }
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function pauseOrFocus(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const target = typeof globalThis.window?.addEventListener === "function" ? globalThis.window : undefined;
    const cleanup = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      target?.removeEventListener("focus", onWake);
    };
    const onWake = () => {
      cleanup();
      resolve();
    };
    const onAbort = () => {
      cleanup();
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(onWake, ms);
    signal.addEventListener("abort", onAbort, { once: true });
    target?.addEventListener("focus", onWake, { once: true });
  });
}

export interface VerifyRepairOutcome {
  refreshed: true | false | "unknown";
  note?: string;
}

export function verifyRepairOutcome(job: Job | ToolJob | undefined): VerifyRepairOutcome {
  const metrics = job?.result && "metrics" in job.result ? job.result.metrics : undefined;
  if (metrics && typeof metrics === "object" && "timestamp_refreshed" in metrics) {
    if (metrics.timestamp_refreshed === true) return { refreshed: true };
    if (metrics.timestamp_refreshed === false) {
      const reason = "reason" in metrics && typeof metrics.reason === "string" ? metrics.reason.trim() : "";
      return {
        refreshed: false,
        note: reason || message("next.library.repair.verifyReadonly"),
      };
    }
  }
  return { refreshed: "unknown" };
}

export function repairJobError(job: Job | ToolJob): string | undefined {
  const err =
    job.error ?? ("error" in (job.result ?? {}) ? (job.result as { error?: { message?: string } }).error : undefined);
  if (typeof err?.message === "string" && err.message.trim()) return err.message.trim();
  const metrics = job.result && "metrics" in job.result ? job.result.metrics : undefined;
  const reason = metrics && typeof metrics === "object" && "reason" in metrics ? metrics.reason : undefined;
  return typeof reason === "string" && reason.trim() ? reason.trim() : undefined;
}

export async function waitForRepairJob(
  id: string,
  signal: AbortSignal,
  api?: JobsApi,
  pollMs = 600,
  options?: {
    retryMs?: number;
    onStatus?: (status: string) => void;
    onTerminal?: (job: Job | ToolJob) => void;
    onTransientError?: () => void;
    onRecovered?: () => void;
  }
): Promise<"succeeded" | "failed" | "cancelled"> {
  let hadTransientError = false;
  while (true) {
    signal.throwIfAborted();
    try {
      const job = api ? await api.get(id, signal) : await lookupJob(id, signal);
      signal.throwIfAborted();
      if (hadTransientError) {
        hadTransientError = false;
        options?.onRecovered?.();
      }
      options?.onStatus?.(job.status);
      if (isTerminalDownloadStatus(job.status)) {
        options?.onTerminal?.(job);
        return job.status === "succeeded" ? "succeeded" : job.status === "cancelled" ? "cancelled" : "failed";
      }
      await pause(pollMs, signal);
    } catch (error) {
      if (signal.aborted) throw error;
      if (
        (error instanceof ApiError || error instanceof JobRequestError) &&
        error.status === 404 &&
        error.code === "unknown_job"
      ) {
        throw error;
      }
      hadTransientError = true;
      options?.onTransientError?.();
      await pauseOrFocus(options?.retryMs ?? Math.max(pollMs, 2_000), signal);
    }
  }
}
