import { untrack } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { conversions } from "./convert.ts";
import { hirisplexOp } from "./hirisplex-s.ts";
import { isStringArray } from "../json.ts";
import { sharedJobsStore } from "../jobs/store.svelte.ts";
import { readSavedResults, type SavedResult, type SavedResultSummary } from "./saved-results-fetch.ts";

export type { SavedResult };

const ops = new Set([
  ...conversions.map(({ op }) => op),
  "ancestry/admixture",
  "lineage/y",
  "lineage/mt",
  "reads/extract",
  "consensus/dfasta",
  "info/chip",
]);

export function resultRevision(jobs: readonly SavedResultSummary[]) {
  return jobs
    .filter(({ op, status }) => (ops.has(op) || op === hirisplexOp) && status === "succeeded")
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
  operations: ReadonlySet<string> = ops
) {
  const store = sharedJobsStore();
  const queries = new SvelteMap<string, Query>();
  let retry = $state(0);
  const revision = $derived(`${retry}:${getRevision()}`);
  const paths = $derived(JSON.stringify([...new SvelteSet(getSources())]));
  const storeLoading = $derived(Boolean(store?.loading));
  // Derive a primitive string key from only the succeeded jobs relevant to `operations`
  // so routine background polls (which allocate a fresh `store.snapshot` array with the
  // same jobs) do NOT re-trigger `$effect` and blink the rendered results.
  const candidateJobsKey = $derived.by(() => {
    if (!store?.complete) return "";
    const entries: string[] = [];
    for (const job of store.snapshot) {
      if (job.status !== "succeeded" || !operations.has(job.op)) continue;
      const jobPaths = job.inputs?.paths ?? [];
      entries.push(`${job.id}\0${jobPaths.join("\0")}`);
    }
    entries.sort();
    return `complete:${entries.join("\n")}`;
  });
  $effect(() => {
    const parsed: unknown = JSON.parse(paths);
    const version = revision;
    const candidateSpec = candidateJobsKey;
    if (!isStringArray(parsed) || !parsed.length || !enabled() || storeLoading) return;
    const sources = parsed;
    const sourceSet = new SvelteSet(sources);
    const controller = new AbortController();
    // Prune removed sources only (untracked so reading queries.keys() never
    // makes this $effect re-run when queries.set() stores a completed lookup!).
    untrack(() => {
      for (const key of [...queries.keys()]) {
        if (!sourceSet.has(key)) queries.delete(key);
      }
    });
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
    if (candidateSpec.startsWith("complete:")) {
      candidateSources = Object.create(null) as Record<string, true>;
      const body = candidateSpec.slice("complete:".length);
      if (body) {
        for (const line of body.split("\n")) {
          const parts = line.split("\0");
          for (let i = 1; i < parts.length; i += 1) {
            const p = parts[i];
            if (!p) continue;
            const key = normalizedSourceKey(p);
            if (key === null) {
              uncertainJobPath = true;
              break;
            }
            candidateSources[key] = true;
          }
          if (uncertainJobPath) break;
        }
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
      if (!query) return { state: "checking" };
      if (query.revision === revision) return query.lookup;
      // Keep already-rendered ready results visible while revalidating in the
      // background; explicit retry after an error returns to "checking" immediately.
      return query.lookup.state === "ready" ? query.lookup : { state: "checking" };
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
