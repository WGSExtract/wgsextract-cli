import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { request } from "./operations.ts";
import { conversions } from "./convert.ts";
import { hirisplexOp } from "./hirisplex-s.ts";
import type { YResultJob } from "../sample-sex.ts";
import { isStringArray } from "../json.ts";

type Summary = { id: string; op: string; status: string };
export type SavedResult = Summary &
  YResultJob & {
    finished?: string;
    recipe_selector?: string;
    result?: {
      metrics?: Record<string, unknown>;
      details?: Record<string, unknown>;
      outputs?: { path: string; role?: string; label?: string; size_bytes?: number | null }[];
    };
  };

const ops = new Set([
  ...conversions.map(({ op }) => op),
  "ancestry/admixture",
  "lineage/y",
  "lineage/mt",
  "reads/extract",
  "consensus/dfasta",
]);

export function resultRevision(jobs: readonly Summary[]) {
  return jobs
    .filter(({ op, status }) => (ops.has(op) || op === hirisplexOp) && status === "succeeded")
    .map(({ id }) => id)
    .sort()
    .join(",");
}

async function readResults(source: string, signal: AbortSignal, operations: ReadonlySet<string>) {
  const listing = (await request(`/v1/jobs?${new URLSearchParams({ source })}`, { signal })) as
    { jobs?: Summary[] } | undefined;
  if (!Array.isArray(listing?.jobs)) throw new Error("Missing saved results");
  return Promise.all(
    listing.jobs
      .filter(({ op, status }) => operations.has(op) && status === "succeeded")
      .map(async ({ id, op }) => {
        const saved = (await request(`/v1/jobs/${encodeURIComponent(id)}`, { signal })) as SavedResult | undefined;
        if (saved?.id !== id || saved.op !== op || saved.status !== "succeeded" || !saved.result) {
          throw new Error("Missing saved result");
        }
        return saved;
      })
  );
}

export type ResultLookup = { state: "checking" | "unavailable" } | { state: "ready"; jobs: SavedResult[] };
type Query = { revision: string; lookup: ResultLookup };

export function useSavedResults(
  getSources: () => string[],
  getRevision: () => string,
  enabled: () => boolean,
  operations: ReadonlySet<string> = ops
) {
  const queries = new SvelteMap<string, Query>();
  let retry = $state(0);
  const revision = $derived(`${retry}:${getRevision()}`);
  const paths = $derived(JSON.stringify([...new SvelteSet(getSources())]));
  $effect(() => {
    const parsed: unknown = JSON.parse(paths);
    const version = revision;
    if (!isStringArray(parsed) || !parsed.length || !enabled()) return;
    const sources = parsed;
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(20_000)]);
    queries.clear();
    const update = (source: string, lookup: ResultLookup) => {
      if (!controller.signal.aborted) {
        queries.set(source, { revision: version, lookup });
      }
    };
    const timer = setTimeout(() => {
      let next = 0;
      async function worker() {
        while (!controller.signal.aborted && next < sources.length) {
          const source = sources[next++];
          if (source === undefined) continue;
          try {
            update(source, { state: "ready", jobs: await readResults(source, signal, operations) });
          } catch {
            update(source, { state: "unavailable" });
          }
        }
      }
      void Promise.all(Array.from({ length: Math.min(3, sources.length) }, worker));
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
