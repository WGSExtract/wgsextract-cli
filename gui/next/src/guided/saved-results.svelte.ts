import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { conversions } from "./convert.ts";
import { hirisplexOp } from "./hirisplex-s.ts";
import { isStringArray } from "../json.ts";
import { sharedJobsStore } from "../jobs/store.svelte.ts";
import { readSavedResults, type SavedResult, type SavedResultSummary } from "./saved-results-fetch.ts";

export type { SavedResult };

export const guidedResultOps: ReadonlySet<string> = new SvelteSet([
  ...conversions.map(({ op }) => op),
  "ancestry/admixture",
  "lineage/y",
  "lineage/mt",
  "reads/extract",
  "consensus/dfasta",
]);

export const fileOriginOps: ReadonlySet<string> = new SvelteSet([
  "info",
  "fastq/info",
  "vcf/info",
  "info/calculate-coverage",
  "info/coverage-sample",
]);

export function resultRevision(jobs: readonly SavedResultSummary[]) {
  return jobs
    .filter(
      ({ op, status }) =>
        (guidedResultOps.has(op) || fileOriginOps.has(op) || op === hirisplexOp) && status === "succeeded"
    )
    .map(({ id }) => id)
    .sort()
    .join(",");
}

export type ResultLookup = { state: "checking" | "unavailable" } | { state: "ready"; jobs: SavedResult[] };
type Query = { revision: string; lookup: ResultLookup };

/** Normalize a source path to match daemon `normalizedComparePath` equivalence.
 * Returns `null` when dot-segments make client-side equivalence uncertain so
 * the caller falls back to the authoritative server lookup. */
function normalizedSourceKey(raw: string): string | null {
  const isWindows = /^[a-z]:[\\/]/i.test(raw) || raw.startsWith("\\\\");
  const normalized = isWindows ? raw.replace(/\//g, "\\") : raw;
  const sep = isWindows ? "\\" : "/";
  const parts = normalized.split(sep);
  for (const part of parts) {
    if (part === "." || part === "..") return null;
  }
  if (isWindows) {
    // JS and Go case-fold some non-ASCII characters differently (e.g. Greek final sigma);
    // fall back to authoritative server validation for non-ASCII Windows paths.
    if (/[^\x20-\x7e]/.test(normalized)) return null;
    const unc = normalized.startsWith("\\\\");
    const collapsed = (unc ? "\\\\" : "") + normalized.replace(/^\\\\/, "").replace(/\\+/g, "\\");
    const trimmed = /^[a-z]:\\$/i.test(collapsed) ? collapsed : collapsed.replace(/\\+$/, "");
    return trimmed.toLowerCase();
  }
  const collapsed = normalized.replace(/\/+/g, "/");
  return collapsed.length > 1 ? collapsed.replace(/\/+$/, "") : collapsed;
}

export function useSavedResults(
  getSources: () => string[],
  getRevision: () => string,
  enabled: () => boolean,
  operations: ReadonlySet<string> = guidedResultOps
) {
  const store = sharedJobsStore();
  const queries = new SvelteMap<string, Query>();
  let retry = $state(0);
  const revision = $derived(`${retry}:${getRevision()}`);
  const paths = $derived(JSON.stringify([...new SvelteSet(getSources())]));
  const storeLoading = $derived(Boolean(store?.loading));
  const completeJobs = $derived(store?.complete ? store.snapshot : undefined);
  $effect(() => {
    const parsed: unknown = JSON.parse(paths);
    const version = revision;
    const knownJobs = completeJobs;
    if (!isStringArray(parsed) || !parsed.length || !enabled() || storeLoading) return;
    const sources = parsed;
    const controller = new AbortController();
    queries.clear();
    const update = (source: string, lookup: ResultLookup) => {
      if (!controller.signal.aborted) {
        queries.set(source, { revision: version, lookup });
      }
    };

    // When /api/next/jobs returned the complete local job list (with inputs.paths),
    // sources with ZERO matching succeeded jobs cannot have a saved result and need
    // no HTTP call. Any source with 1+ candidate jobs (or uncertain path equivalence)
    // still uses the server-validated /v1/jobs?source=... lookup so allowed-folder,
    // fingerprint, and sample-selection checks remain authoritative.
    let candidateSources: Record<string, true> | undefined;
    let uncertainJobPath = false;
    if (knownJobs) {
      candidateSources = Object.create(null) as Record<string, true>;
      for (const job of knownJobs) {
        if (job.status !== "succeeded" || !operations.has(job.op)) continue;
        const pathsForJob = job.inputs?.paths;
        if (!pathsForJob?.length) continue;
        for (const p of pathsForJob) {
          const key = normalizedSourceKey(p);
          if (key === null) {
            uncertainJobPath = true;
            break;
          }
          candidateSources[key] = true;
        }
        if (uncertainJobPath) break;
      }
      if (uncertainJobPath) candidateSources = undefined;
    }

    const toFetch: string[] = [];
    for (const source of sources) {
      const key = normalizedSourceKey(source);
      if (candidateSources && key !== null && !candidateSources[key]) {
        update(source, { state: "ready", jobs: [] });
        continue;
      }
      toFetch.push(source);
    }
    if (!toFetch.length) return () => controller.abort();

    const timer = setTimeout(() => {
      let next = 0;
      async function worker() {
        while (!controller.signal.aborted && next < toFetch.length) {
          const source = toFetch[next++];
          if (!source) break;
          try {
            const jobs = await readSavedResults(source, controller.signal, operations);
            update(source, { state: "ready", jobs });
          } catch {
            update(source, { state: "unavailable" });
          }
        }
      }
      void Promise.all(Array.from({ length: Math.min(3, toFetch.length) }, worker));
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  });
  return {
    forSource(source: string): ResultLookup {
      if (!enabled()) return { state: "unavailable" };
      const query = queries.get(source);
      return query?.revision === revision ? query.lookup : { state: "checking" };
    },
    retry() {
      retry += 1;
    },
  };
}

export function resultFor(lookup: ResultLookup, op: string, selector?: string) {
  return lookup.state === "ready"
    ? lookup.jobs.find((job) => job.op === op && (!selector || job.recipe_selector === selector))
    : undefined;
}

export function outputName(path: string) {
  return path.slice(Math.max(path.lastIndexOf("/"), /^[a-z]:/i.test(path) ? path.lastIndexOf("\\") : -1) + 1);
}
