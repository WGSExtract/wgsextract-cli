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

/** Full 256-bit deterministic lowercase base36 key derived from an internal ID. */
export function idKey(id: string): string {
  const cached = keyCache.get(id);
  if (cached) return cached;
  const key = BigInt(`0x${sha256Hex(id)}`)
    .toString(36)
    .padStart(FULL_KEY_WIDTH, "0");
  if (keyCache.size >= MAX_KEY_CACHE) {
    const oldest = keyCache.keys().next().value;
    if (oldest !== undefined) keyCache.delete(oldest);
  }
  keyCache.set(id, key);
  return key;
}

/** Deterministic base36 suffix derived from the full ID, extended until unique among known IDs. */
export function idSuffix(id: string, knownIds?: Iterable<string>): string {
  const key = idKey(id);
  if (!knownIds) return key.slice(0, SUFFIX_WIDTH);
  const otherKeys: string[] = [];
  for (const other of knownIds) {
    if (other !== id) otherKeys.push(idKey(other));
  }
  if (!otherKeys.length) return key.slice(0, SUFFIX_WIDTH);
  for (let len = SUFFIX_WIDTH; len < key.length; len += 1) {
    const prefix = key.slice(0, len);
    if (!otherKeys.some((other) => other.startsWith(prefix))) return prefix;
  }
  return key;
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
  knownIds?: Iterable<string>
): string {
  const suffix = idSuffix(id, knownIds);
  if (!useNames || !name) return suffix;
  const stem = slugifyName(name);
  return stem ? `${stem}-${suffix}` : suffix;
}

export function personSlug(
  person: { id: string; name?: string },
  useNames = true,
  knownIds?: Iterable<string>
): string {
  return entitySlug(person.id, person.name, useNames, knownIds);
}

export function fileSlug(file: { id: string; name?: string }, useNames = true, knownIds?: Iterable<string>): string {
  return entitySlug(file.id, file.name, useNames, knownIds);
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

/** Resolves a person or file from a path segment by exact full ID (preferred) or unique full-ID suffix prefix. */
export function resolveBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segment: string | undefined
): SlugResolution<T> {
  if (!segment) return { status: "empty" };
  const decoded = decodeSegment(segment);
  const exact = items.find((item) => item.id === decoded);
  if (exact) return { status: "matched", item: exact };
  const suffix = extractSuffix(decoded);
  if (!VALID_SUFFIX.test(suffix)) return { status: "not_found" };
  const matches = items.filter((item) => idKey(item.id).startsWith(suffix));
  if (matches.length === 1) return { status: "matched", item: matches[0] };
  if (matches.length > 1) return { status: "ambiguous" };
  return { status: "not_found" };
}

/** Returns the uniquely matched item for a path segment, or undefined when missing or ambiguous. */
export function findBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segment: string | undefined
): T | undefined {
  const resolved = resolveBySlug(items, segment);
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
      } else if (parsed && typeof parsed === "object") {
        for (const value of Object.values(parsed as Record<string, unknown>)) {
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

/** Resolves a job slug from known jobs or the current tab's cache, rejecting ambiguous prefixes. */
export function resolveJob(segment: string, jobs: Iterable<{ id: string }>): JobResolution {
  const list = [...jobs];
  const exact = list.find((job) => job.id === segment);
  if (exact) return { status: "matched", id: exact.id };
  if (HEX_PREFIX.test(segment)) {
    const key = segment.toLowerCase();
    const matches = list.filter((job) => compactJobHex(job.id)?.startsWith(key));
    if (matches.length === 1) return { status: "matched", id: matches[0].id };
    if (matches.length > 1) return { status: "ambiguous" };
    const cached = loadCachedJobIds();
    if (cached.includes(segment)) return { status: "matched", id: segment };
    const cachedMatches = cached.filter((id) => compactJobHex(id)?.startsWith(key));
    if (cachedMatches.length === 1) return { status: "matched", id: cachedMatches[0] };
    if (cachedMatches.length > 1) return { status: "ambiguous" };
    return { status: "unresolved" };
  }
  return { status: "matched", id: segment };
}

/** Resolves a job slug to its unique ID, or undefined when unresolved or ambiguous. */
export function resolveJobId(segment: string, jobs: Iterable<{ id: string }>): string | undefined {
  const resolved = resolveJob(segment, jobs);
  return resolved.status === "matched" ? resolved.id : undefined;
}
