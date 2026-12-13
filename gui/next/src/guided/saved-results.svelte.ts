import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { conversions } from "./convert.ts";
import { hirisplexOp } from "./hirisplex-s.ts";
import { isStringArray } from "../json.ts";
import { sharedJobsStore } from "../jobs/store.svelte.ts";
import {
  readSavedResults,
  readSavedResultsByIds,
  type SavedResult,
  type SavedResultSummary,
} from "./saved-results-fetch.ts";

export type { SavedResult };

const MAX_RESULT_CACHE = 512;
const savedResultCache = new SvelteMap<string, SavedResult[]>();

function rememberCached(key: string, jobs: SavedResult[]) {
  if (savedResultCache.size >= MAX_RESULT_CACHE) {
    const oldest = savedResultCache.keys().next().value;
    if (oldest !== undefined) savedResultCache.delete(oldest);
  }
  savedResultCache.set(key, jobs);
}

const ops = new Set([
  ...conversions.map(({ op }) => op),
  "ancestry/admixture",
  "lineage/y",
  "lineage/mt",
  "reads/extract",
  "consensus/dfasta",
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

export function useSavedResults(
  getSources: () => string[],
  getRevision: () => string,
  enabled: () => boolean,
  operations: ReadonlySet<string> = ops
) {
  const store = sharedJobsStore();
  const opsKey = [...operations].sort().join(",");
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
    // index succeeded matching jobs in memory to avoid an N+1 /v1/jobs?source=... storm.
    let bySource: SvelteMap<string, SavedResultSummary[]> | undefined;
    if (knownJobs) {
      bySource = new SvelteMap();
      for (const job of knownJobs) {
        if (job.status !== "succeeded" || !operations.has(job.op)) continue;
        const pathsForJob = job.inputs?.paths;
        if (!pathsForJob?.length) continue;
        for (const p of pathsForJob) {
          const list = bySource.get(p);
          if (list) list.push(job);
          else bySource.set(p, [job]);
        }
      }
    }

    const toFetch: { source: string; candidates?: SavedResultSummary[] }[] = [];
    for (const source of sources) {
      const cacheKey = `${version}\0${opsKey}\0${source}`;
      const cached = savedResultCache.get(cacheKey);
      if (cached !== undefined) {
        update(source, { state: "ready", jobs: cached });
        continue;
      }
      if (bySource) {
        const candidates = bySource.get(source);
        if (!candidates?.length) {
          rememberCached(cacheKey, []);
          update(source, { state: "ready", jobs: [] });
          continue;
        }
        toFetch.push({ source, candidates });
      } else {
        toFetch.push({ source });
      }
    }
    if (!toFetch.length) return () => controller.abort();

    const timer = setTimeout(() => {
      let next = 0;
      async function worker() {
        while (!controller.signal.aborted && next < toFetch.length) {
          const item = toFetch[next++];
          if (!item) break;
          const cacheKey = `${version}\0${opsKey}\0${item.source}`;
          try {
            const jobs = item.candidates
              ? await readSavedResultsByIds(item.candidates, controller.signal, operations)
              : await readSavedResults(item.source, controller.signal, operations);
            rememberCached(cacheKey, jobs);
            update(item.source, { state: "ready", jobs });
          } catch {
            update(item.source, { state: "unavailable" });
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
