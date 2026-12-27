import { untrack } from "svelte";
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
  "consensus/cfasta",
  "microarray/identify",
]);

export const fileOriginOps: ReadonlySet<string> = new SvelteSet(["inspect", "qc/coverage"]);

export const fileDetailOps: ReadonlySet<string> = new SvelteSet([
  ...guidedResultOps,
  ...fileOriginOps,
  hirisplexOp,
  "inspect/build",
  "qc/fastqc",
  "qc/fastp",
  "qc/vcf",
  "qc/contamination",
  "lineage/y-str",
  "lineage/y-private",
  "ancestry/relate",
  "qc/segments",
  "ancestry/roh",
  "report/make",
  "report/diff",
  "health/pgs",
  "health/pharmacogenomics",
  "health/paralogs",
  "health/target-cnv",
  "health/panel/check",
  "call/all",
  "call/small",
  "call/mt",
  "call/y",
  "reads/align",
  "reads/realign",
  "vcf/export",
  "vcf/compare",
  "microarray/make",
  "microarray/compare",
  "microarray/liftover",
  "microarray/merge",
  "sign/create",
  "sign/verify",
]);

const FASTQ_PATH_RE = /\.(?:fastq|fq)(?:\.(?:gz|bgz))?$/i;

function isFastqPath(raw: string): boolean {
  return FASTQ_PATH_RE.test(raw.trim());
}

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
type CandidateJobEntry = readonly [id: string, op: string, paths: readonly string[]];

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
  // Primitive key derived only from relevant succeeded jobs so unrelated active
  // job progress updates never change identity, clear cards, or re-fetch.
  const candidateJobsKey = $derived.by(() => {
    if (!store?.complete) return "incomplete";
    const entries: CandidateJobEntry[] = [];
    for (const job of store.snapshot) {
      if (job.status !== "succeeded" || !operations.has(job.op)) continue;
      entries.push([job.id, job.op, job.inputs?.paths ?? []]);
    }
    entries.sort((a, b) => a[0].localeCompare(b[0]));
    return JSON.stringify(entries);
  });
  $effect(() => {
    const parsed: unknown = JSON.parse(paths);
    const version = revision;
    const jobsKey = candidateJobsKey;
    const sources = isStringArray(parsed) ? parsed : [];
    const active = enabled();
    const sourceSet = new SvelteSet(active ? sources : []);
    // Prune removed sources BEFORE returning early (even when the source list
    // becomes empty or disabled) so re-adding a path never exposes a stale ready
    // receipt before revalidation. Untracked so reading queries.keys() never
    // subscribes this effect to its own writes.
    untrack(() => {
      for (const existing of [...queries.keys()]) {
        if (!sourceSet.has(existing)) queries.delete(existing);
      }
    });
    if (!sources.length || !active || storeLoading) return;
    const controller = new AbortController();
    const update = (source: string, lookup: ResultLookup) => {
      if (!controller.signal.aborted) {
        queries.set(source, { revision: version, lookup });
      }
    };

    // When /api/next/jobs returned the complete local job list (with inputs.paths),
    // sources with ZERO matching succeeded jobs cannot have a saved result and need
    // no HTTP call. Any source with 1+ candidate jobs (or a FASTQ file when any
    // FASTQ inspect receipt exists, since sibling R2 may not be listed in inputs.paths)
    // uses the authoritative daemon /v1/jobs?source=... lookup.
    let candidateSources: Record<string, true> | undefined;
    let hasFastqCandidate = false;
    let uncertainJobPath = false;
    if (jobsKey !== "incomplete") {
      const entries = JSON.parse(jobsKey) as CandidateJobEntry[];
      candidateSources = Object.create(null) as Record<string, true>;
      for (const [, op, pathsForJob] of entries) {
        if (op === "qc/fastqc" || (op === "inspect" && (!pathsForJob.length || pathsForJob.some(isFastqPath)))) {
          hasFastqCandidate = true;
        }
        if (!pathsForJob.length) continue;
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
      const allowFastqSibling = hasFastqCandidate && isFastqPath(source);
      if (candidateSources && key !== null && !candidateSources[key] && !allowFastqSibling) {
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
      if (!query) return { state: "checking" };
      if (query.revision === revision || query.lookup.state === "ready") return query.lookup;
      return { state: "checking" };
    },
    retry() {
      retry += 1;
    },
  };
}

export function resultFor(lookup: ResultLookup, op: string, selector?: string) {
  return lookup.state === "ready"
    ? lookup.jobs.find((job) => {
        if (job.op !== op) return false;
        if (!selector) return true;
        const actual = job.recipe_selector ?? (typeof job.params?.to === "string" ? job.params.to : undefined);
        return actual === selector;
      })
    : undefined;
}

export function outputName(path: string) {
  return path.slice(Math.max(path.lastIndexOf("/"), /^[a-z]:/i.test(path) ? path.lastIndexOf("\\") : -1) + 1);
}
