import { sha256Hex } from "./sha256.ts";

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const LONG_JOB_HEX = /^[0-9a-f]{32,}$/i;
const SHORT_JOB_HEX = /^[0-9a-f]{8,31}$/i;
const HEX_PREFIX = /^[0-9a-f]{8,}$/i;
const VALID_SUFFIX = /^[0-9a-z]{6,}$/;
const SUFFIX_WIDTH = 6;
const FULL_KEY_WIDTH = 50;
const SHORT_JOB_WIDTH = 8;
const MAX_STEM_LENGTH = 40;
const MAX_KEY_CACHE = 2048;

const keyCache = new Map<string, string>();

function computeKey(id: string, hash: (value: string) => string = sha256Hex): string {
  return BigInt(`0x${hash(id)}`)
    .toString(36)
    .padStart(FULL_KEY_WIDTH, "0");
}

function commonPrefixLength(a: string, b: string): number {
  const limit = Math.min(a.length, b.length);
  let i = 0;
  while (i < limit && a.charCodeAt(i) === b.charCodeAt(i)) i += 1;
  return i;
}

/** Full 256-bit deterministic lowercase base36 key derived from an internal ID. */
export function idKey(id: string): string {
  const cached = keyCache.get(id);
  if (cached) return cached;
  const key = computeKey(id);
  if (keyCache.size >= MAX_KEY_CACHE) {
    const oldest = keyCache.keys().next().value;
    if (oldest !== undefined) keyCache.delete(oldest);
  }
  keyCache.set(id, key);
  return key;
}

/** Precomputes an id -> full base36 key map, reusing prior entries without thrashing the bounded fallback cache. */
export function buildKeyMap(
  ids: Iterable<string>,
  previous?: ReadonlyMap<string, string>,
  hash?: (value: string) => string
): Map<string, string> {
  const keys = new Map<string, string>();
  for (const id of ids) {
    if (keys.has(id)) continue;
    keys.set(id, previous?.get(id) ?? keyCache.get(id) ?? computeKey(id, hash));
  }
  return keys;
}

/** Precomputes the shortest unique base36 suffix (min 6 chars) for every ID in a key map in O(n log n). */
export function buildSuffixMap(keyMap: ReadonlyMap<string, string>): Map<string, string> {
  const entries = [...keyMap.entries()].sort((a, b) => (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  const suffixes = new Map<string, string>();
  for (let i = 0; i < entries.length; i += 1) {
    const current = entries[i];
    if (!current) continue;
    const [id, key] = current;
    const prev = entries[i - 1];
    const next = entries[i + 1];
    const prevLcp = prev ? commonPrefixLength(key, prev[1]) : 0;
    const nextLcp = next ? commonPrefixLength(key, next[1]) : 0;
    const len = Math.min(key.length, Math.max(SUFFIX_WIDTH, Math.max(prevLcp, nextLcp) + 1));
    suffixes.set(id, key.slice(0, len));
  }
  return suffixes;
}

function isKeyMap(value: Iterable<string> | ReadonlyMap<string, string>): value is ReadonlyMap<string, string> {
  return value instanceof Map;
}

/** Deterministic base36 suffix derived from the full ID, extended until unique among known IDs or a precomputed key map. */
export function idSuffix(id: string, known?: Iterable<string> | ReadonlyMap<string, string>): string {
  if (!known) return idKey(id).slice(0, SUFFIX_WIDTH);
  if (isKeyMap(known)) {
    const key = known.get(id) ?? idKey(id);
    let maxLcp = 0;
    for (const [otherId, otherKey] of known) {
      if (otherId !== id) {
        const lcp = commonPrefixLength(key, otherKey);
        if (lcp > maxLcp) maxLcp = lcp;
      }
    }
    return key.slice(0, Math.min(key.length, Math.max(SUFFIX_WIDTH, maxLcp + 1)));
  }
  const key = idKey(id);
  let maxLcp = 0;
  for (const other of known) {
    if (other !== id) {
      const lcp = commonPrefixLength(key, idKey(other));
      if (lcp > maxLcp) maxLcp = lcp;
    }
  }
  return key.slice(0, Math.min(key.length, Math.max(SUFFIX_WIDTH, maxLcp + 1)));
}

/** Formats `<name>-<suffix>` from a precomputed suffix when names are enabled, or `<suffix>` when names are hidden. */
export function formatEntitySlug(suffix: string, name: string | undefined, useNames: boolean): string {
  if (!useNames || !name) return suffix;
  const stem = slugifyName(name);
  return stem ? `${stem}-${suffix}` : suffix;
}

export function isValidSuffix(suffix: string): boolean {
  return VALID_SUFFIX.test(suffix);
}

/** Lowercase ASCII URL slug from a display or file name, or empty when no Latin alphanumerics remain. */
export function slugifyName(name: string, maxLength = MAX_STEM_LENGTH): string {
  const folded = name
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (folded.length <= maxLength) return folded;
  return folded.slice(0, maxLength).replace(/-+$/, "");
}

/** Readable `<name>-<suffix>` slug when names are enabled, or `<suffix>` when names are hidden. */
export function entitySlug(
  id: string,
  name: string | undefined,
  useNames: boolean,
  known?: Iterable<string> | ReadonlyMap<string, string>
): string {
  return formatEntitySlug(idSuffix(id, known), name, useNames);
}

export function personSlug(
  person: { id: string; name?: string },
  useNames = true,
  known?: Iterable<string> | ReadonlyMap<string, string>
): string {
  return entitySlug(person.id, person.name, useNames, known);
}

export function fileSlug(
  file: { id: string; name?: string },
  useNames = true,
  known?: Iterable<string> | ReadonlyMap<string, string>
): string {
  return entitySlug(file.id, file.name, useNames, known);
}

export function decodeSegment(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

export function extractSuffix(segment: string): string {
  const decoded = decodeSegment(segment);
  const dash = decoded.lastIndexOf("-");
  return (dash >= 0 ? decoded.slice(dash + 1) : decoded).toLowerCase();
}

export type SlugResolution<T> =
  { status: "empty" } | { status: "matched"; item: T } | { status: "not_found" } | { status: "ambiguous" };

/** Resolves a person or file from a path segment by unique full-ID suffix prefix. */
export function resolveBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segment: string | undefined,
  keys?: ReadonlyMap<string, string>
): SlugResolution<T> {
  if (!segment) return { status: "empty" };
  const suffix = extractSuffix(segment);
  if (!VALID_SUFFIX.test(suffix)) return { status: "not_found" };
  const matches = items.filter((item) => (keys?.get(item.id) ?? idKey(item.id)).startsWith(suffix));
  const [only] = matches;
  if (matches.length === 1 && only !== undefined) return { status: "matched", item: only };
  if (matches.length > 1) return { status: "ambiguous" };
  return { status: "not_found" };
}

/** Resolves multiple segments against one item list, reusing a precomputed key map or building one once for the snapshot. */
export function resolveManyBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segments: readonly string[],
  keys?: ReadonlyMap<string, string>,
  hash?: (value: string) => string
): { item: string; lookup: SlugResolution<T> }[] {
  const resolvedKeys =
    keys && items.every((entry) => keys.has(entry.id))
      ? keys
      : buildKeyMap(
          items.map((entry) => entry.id),
          keys,
          hash
        );
  return segments.map((item) => ({ item, lookup: resolveBySlug(items, item, resolvedKeys) }));
}

/** Returns the uniquely matched item for a path segment, or undefined when missing or ambiguous. */
export function findBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segment: string | undefined,
  keys?: ReadonlyMap<string, string>
): T | undefined {
  const resolved = resolveBySlug(items, segment, keys);
  return resolved.status === "matched" ? resolved.item : undefined;
}

function compactJobHex(id: string): string | undefined {
  if (UUID_PATTERN.test(id)) return id.replaceAll("-", "").toLowerCase();
  if (LONG_JOB_HEX.test(id)) return id.toLowerCase();
  return undefined;
}

/** Shortens UUID and long hex job IDs to the shortest unique hex prefix (at least 8 chars), or full ID on collision. */
export function shortJobId(id: string, knownIds?: Iterable<string>): string {
  const hex = compactJobHex(id);
  if (!hex) return id;
  if (!knownIds) return hex.slice(0, SHORT_JOB_WIDTH);
  const otherHexes: string[] = [];
  const otherRaw = new Set<string>();
  for (const other of knownIds) {
    if (other === id) continue;
    otherRaw.add(other.toLowerCase());
    const otherHex = compactJobHex(other);
    if (otherHex) otherHexes.push(otherHex);
  }
  if (!otherHexes.length && !otherRaw.size) return hex.slice(0, SHORT_JOB_WIDTH);
  for (let len = SHORT_JOB_WIDTH; len < hex.length; len += 1) {
    const prefix = hex.slice(0, len);
    if (!otherRaw.has(prefix) && !otherHexes.some((other) => other.startsWith(prefix))) return prefix;
  }
  return id;
}

export function isShortJobSlug(segment: string): boolean {
  return SHORT_JOB_HEX.test(segment);
}

const knownCachedJobs = new Set<string>();
const JOB_CACHE_KEY = "wgse-next-job-ids";
const MAX_CACHED_JOBS = 64;

function loadCachedJobIds(): string[] {
  try {
    const raw = sessionStorage.getItem(JOB_CACHE_KEY);
    if (raw) {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        for (const value of parsed) {
          if (typeof value === "string") knownCachedJobs.add(value);
        }
      }
    }
  } catch {
    /* sessionStorage unavailable in Node tests or restricted environments. */
  }
  return [...knownCachedJobs];
}

export function clearJobIdCache(): void {
  knownCachedJobs.clear();
  try {
    sessionStorage.removeItem(JOB_CACHE_KEY);
  } catch {
    /* In-memory only. */
  }
}

export function rememberShortJobId(id: string, knownIds?: Iterable<string>): string {
  if (compactJobHex(id)) {
    loadCachedJobIds();
    knownCachedJobs.add(id);
    while (knownCachedJobs.size > MAX_CACHED_JOBS) {
      const oldest = knownCachedJobs.values().next().value;
      if (oldest !== undefined) knownCachedJobs.delete(oldest);
    }
    try {
      sessionStorage.setItem(JOB_CACHE_KEY, JSON.stringify([...knownCachedJobs]));
    } catch {
      /* In-memory only. */
    }
  }
  const combined = knownIds ? new Set([...knownIds, ...knownCachedJobs]) : knownCachedJobs;
  return shortJobId(id, combined);
}

export type JobResolution = { status: "matched"; id: string } | { status: "ambiguous" } | { status: "unresolved" };

/** Resolves a job slug against the union of listed jobs and the current tab's cache, rejecting ambiguous prefixes. */
export function resolveJob(segment: string, jobs: Iterable<{ id: string }>): JobResolution {
  const unionIds = new Set<string>();
  for (const job of jobs) unionIds.add(job.id);
  for (const id of loadCachedJobIds()) unionIds.add(id);

  if (unionIds.has(segment)) return { status: "matched", id: segment };
  if (HEX_PREFIX.test(segment)) {
    const key = segment.toLowerCase();
    const matches: string[] = [];
    for (const id of unionIds) {
      if (compactJobHex(id)?.startsWith(key)) matches.push(id);
    }
    const [only] = matches;
    if (matches.length === 1 && only !== undefined) return { status: "matched", id: only };
    if (matches.length > 1) return { status: "ambiguous" };
    return { status: "unresolved" };
  }
  return { status: "matched", id: segment };
}

export type JobRouteResolution =
  { status: "empty" } | { status: "resolving" } | { status: "ambiguous" } | { status: "matched"; id: string };

/** Resolves a route job slug against listed and cached IDs, waiting for the first jobs snapshot before accepting a short prefix. */
export function resolveJobRoute(
  segment: string | null | undefined,
  jobs: Iterable<{ id: string }>,
  jobsReady: boolean
): JobRouteResolution {
  if (!segment) return { status: "empty" };
  const lookup = resolveJob(segment, jobs);
  if (lookup.status === "ambiguous") return { status: "ambiguous" };
  if (isShortJobSlug(segment) && !jobsReady) return { status: "resolving" };
  return { status: "matched", id: lookup.status === "matched" ? lookup.id : segment };
}

/** Resolves a job slug to its unique ID, or undefined when unresolved or ambiguous. */
export function resolveJobId(segment: string, jobs: Iterable<{ id: string }>): string | undefined {
  const resolved = resolveJob(segment, jobs);
  return resolved.status === "matched" ? resolved.id : undefined;
}
