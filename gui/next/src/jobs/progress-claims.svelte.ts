import { getContext, setContext, untrack } from "svelte";
import { SvelteSet } from "svelte/reactivity";

export interface ProgressClaims {
  readonly ids: ReadonlySet<string>;
  claim(id: string): () => void;
}

const KEY = Symbol("wgse-progress-claims");

const noopClaims: ProgressClaims = {
  ids: new Set<string>(),
  claim: () => () => {},
};

/** Tracks job IDs whose progress view is mounted in the main page so the sidebar skips them. */
export function createProgressClaims(): ProgressClaims {
  const counts = Object.create(null) as Record<string, number>;
  const ids = new SvelteSet<string>();
  return {
    ids,
    claim(id: string) {
      untrack(() => {
        const next = (counts[id] ?? 0) + 1;
        counts[id] = next;
        if (next === 1) ids.add(id);
      });
      let active = true;
      return () => {
        if (!active) return;
        active = false;
        untrack(() => {
          const next = (counts[id] ?? 1) - 1;
          if (next <= 0) {
            delete counts[id];
            ids.delete(id);
          } else {
            counts[id] = next;
          }
        });
      };
    },
  };
}

export function provideProgressClaims(claims = createProgressClaims()): ProgressClaims {
  setContext(KEY, claims);
  return claims;
}

export function getProgressClaims(): ProgressClaims {
  return getContext<ProgressClaims | undefined>(KEY) ?? noopClaims;
}
