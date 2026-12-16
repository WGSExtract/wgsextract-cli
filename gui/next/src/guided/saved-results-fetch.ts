import { requestJson, RequestError } from "./operations.ts";
import type { YResultJob } from "../sample-sex.ts";

export type SavedResultSummary = { id: string; op: string; status: string };
export type SavedResultInput = { path?: string; canonical_path?: string; role?: string };
export type SavedResult = SavedResultSummary &
  YResultJob & {
    finished?: string;
    recipe_selector?: string;
    result?: {
      inputs?: SavedResultInput[];
      metrics?: Record<string, unknown>;
      details?: Record<string, unknown>;
      outputs?: { path: string; role?: string; label?: string; size_bytes?: number | null }[];
    };
  };

const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;

async function fetchSavedResultsByIds(
  candidates: readonly SavedResultSummary[],
  parentSignal: AbortSignal,
  operations: ReadonlySet<string>,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS
): Promise<SavedResult[]> {
  const matching = candidates.filter(({ op, status }) => operations.has(op) && status === "succeeded");
  if (!matching.length) return [];
  const settled = await Promise.allSettled(
    matching.map(async ({ id, op }) => {
      const jobSignal = AbortSignal.any([parentSignal, AbortSignal.timeout(timeoutMs)]);
      let saved: SavedResult | undefined;
      try {
        saved = (await requestJson(`/v1/jobs/${encodeURIComponent(id)}`, { signal: jobSignal })) as
          SavedResult | undefined;
      } catch (error) {
        if (error instanceof RequestError && error.status === 404) return undefined;
        throw error;
      }
      if (saved?.id !== id || saved.op !== op || saved.status !== "succeeded" || !saved.result) {
        return undefined;
      }
      return saved;
    })
  );
  const results: SavedResult[] = [];
  let rejectedCount = 0;
  let firstRejection: unknown;
  for (const entry of settled) {
    if (entry.status === "fulfilled") {
      if (entry.value) results.push(entry.value);
    } else {
      if (rejectedCount === 0) firstRejection = entry.reason;
      rejectedCount += 1;
    }
  }
  if (results.length === 0 && rejectedCount > 0) {
    throw firstRejection instanceof Error ? firstRejection : new Error("Missing saved results");
  }
  return results;
}

export async function readSavedResults(
  source: string,
  parentSignal: AbortSignal,
  operations: ReadonlySet<string>,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS
): Promise<SavedResult[]> {
  const listSignal = AbortSignal.any([parentSignal, AbortSignal.timeout(timeoutMs)]);
  const listing = (await requestJson(`/v1/jobs?${new URLSearchParams({ source })}`, { signal: listSignal })) as
    { jobs?: SavedResultSummary[] } | undefined;
  if (!Array.isArray(listing?.jobs)) throw new Error("Missing saved results");
  return fetchSavedResultsByIds(listing.jobs, parentSignal, operations, timeoutMs);
}
