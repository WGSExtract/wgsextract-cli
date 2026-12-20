import { pollWhileVisible } from "../poll-visible.ts";
import { JobRequestError, type JobsApi } from "../jobs/api.ts";
import type { DownloadSelection } from "../references/api.ts";
import { ApiError, lookupJob, type Diagnostic, type PublicDownloadTarget } from "./api.ts";
import type { Params } from "./schema.ts";

const missingCodes = new Set(["analysis_data_missing", "public_data_missing"]);
const referenceCodes = new Set(["reference_unconfirmed", "reference_missing"]);
const validKinds = new Set<PublicDownloadTarget["kind"]>(["analysis", "resource", "reference"]);
const networkKeys = new Set(["network", "download", "allow_large_download"]);
const terminalStatuses = new Set(["succeeded", "failed", "cancelled", "interrupted"]);

export function downloadTarget(diagnostic?: Partial<Diagnostic>): PublicDownloadTarget | undefined {
  if (!diagnostic?.code) return;
  if (missingCodes.has(diagnostic.code)) {
    const target = diagnostic.download;
    if (target && validKinds.has(target.kind) && target.id && target.label) return target;
    return;
  }
  if (
    referenceCodes.has(diagnostic.code) &&
    diagnostic.repair?.op === "ref/get" &&
    diagnostic.repair.requires_consent === true &&
    typeof diagnostic.repair.params?.genome === "string"
  ) {
    const id = diagnostic.repair.params.genome.trim();
    if (id) return { kind: "reference", id, label: id };
  }
}

export function blocksDownloadAndRun(target: PublicDownloadTarget, diagnostics: readonly Diagnostic[]): boolean {
  return (
    target.kind === "analysis" &&
    diagnostics.some((diagnostic) => {
      if (diagnostic.severity !== "error") return false;
      const blocker = downloadTarget(diagnostic);
      // A run can only resolve missing assets disclosed for that same analysis.
      return blocker?.kind !== "analysis" || blocker.id !== target.id;
    })
  );
}

export function cleanAnalysisParams(params?: Params): Record<string, unknown> {
  if (!params) return {};
  return Object.fromEntries(Object.entries(params).filter(([key]) => !networkKeys.has(key)));
}

export function selectionFor(target: PublicDownloadTarget, params?: Params): DownloadSelection {
  if (target.kind === "analysis") {
    return {
      kind: "analysis",
      id: target.id,
      label: target.label,
      options: cleanAnalysisParams(params),
    };
  }
  return {
    kind: target.kind,
    id: target.id,
    label: target.label,
    ...(target.options ? { options: target.options } : {}),
  };
}

// Downloads whose job may exist but is not yet confirmed or finished, by
// selection. A prompt that a recheck or edit recreates restores its recovery
// state from here instead of offering a second approval for the same data.
const unresolvedDownloads = new Map<string, string>();

export function selectionKey({ kind, id, options = {} }: DownloadSelection): string {
  // Preflight can relabel the same request after some of its assets arrive.
  const sortedOptions = Object.fromEntries(
    Object.keys(options)
      .sort()
      .map((key) => [key, options[key]])
  );
  return JSON.stringify({ kind, id, options: sortedOptions });
}

export function unresolvedDownload(key: string): string | undefined {
  return unresolvedDownloads.get(key);
}

export function rememberUnresolvedDownload(key: string, id: string): void {
  unresolvedDownloads.set(key, id);
}

export function forgetUnresolvedDownload(key: string, id: string): void {
  if (unresolvedDownloads.get(key) === id) unresolvedDownloads.delete(key);
}

export type PendingDownloadCheck =
  { kind: "found"; job: { id: string; status: string } } | { kind: "missing" } | { kind: "uncertain" };

export function isTerminalDownloadStatus(status: string): boolean {
  return terminalStatuses.has(status);
}

export async function checkPendingDownload(
  id: string,
  signal: AbortSignal,
  api?: JobsApi
): Promise<PendingDownloadCheck> {
  try {
    const job = api ? await api.get(id, signal) : await lookupJob(id, signal);
    return job.id === id ? { kind: "found", job } : { kind: "uncertain" };
  } catch (error) {
    if (signal.aborted) throw error;
    if (
      (error instanceof JobRequestError || error instanceof ApiError) &&
      error.status === 404 &&
      error.code === "unknown_job"
    ) {
      return { kind: "missing" };
    }
    return { kind: "uncertain" };
  }
}

export async function waitForDownload(
  api: JobsApi,
  id: string,
  signal: AbortSignal,
  pollMs = 600
): Promise<"succeeded" | "failed" | "cancelled"> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (error?: unknown, status?: "succeeded" | "failed" | "cancelled") => {
      if (settled) return;
      settled = true;
      signal.removeEventListener("abort", onAbort);
      if (status) resolve(status);
      else reject(error instanceof Error ? error : new Error(String(error)));
    };
    const onAbort = () => finish(signal.reason);
    signal.addEventListener("abort", onAbort, { once: true });
    const stop = pollWhileVisible(
      async (pollSignal) => {
        try {
          const job = await api.get(id, pollSignal);
          signal.throwIfAborted();
          if (terminalStatuses.has(job.status)) {
            finish(
              undefined,
              job.status === "succeeded" ? "succeeded" : job.status === "cancelled" ? "cancelled" : "failed"
            );
            return null;
          }
          return pollMs;
        } catch (error) {
          finish(error);
          return null;
        }
      },
      pollMs,
      { signal }
    );
    if (signal.aborted) {
      stop();
      onAbort();
    }
  });
}
