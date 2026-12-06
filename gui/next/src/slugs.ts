const LONG_HEX = /^[0-9a-f]{16,}$/i;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const LONG_JOB_HEX = /^[0-9a-f]{32,}$/i;
const SHORT_JOB_HEX = /^[0-9a-f]{8}$/i;
const SUFFIX_WIDTH = 6;
const MAX_STEM_LENGTH = 40;
const encoder = new TextEncoder();

/** Deterministic 6-character lowercase base36 suffix derived from an internal ID. */
export function idSuffix(id: string): string {
  const compact = UUID_PATTERN.test(id) ? id.replaceAll("-", "") : id;
  if (LONG_HEX.test(compact)) {
    const bits = parseInt(compact.slice(0, 8), 16) >>> 1;
    return bits.toString(36).padStart(SUFFIX_WIDTH, "0");
  }
  let hash = 0x811c9dc5;
  for (const byte of encoder.encode(id)) {
    hash ^= byte;
    hash = Math.imul(hash, 0x01000193);
  }
  return ((hash >>> 1) & 0x7fffffff).toString(36).padStart(SUFFIX_WIDTH, "0");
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
export function entitySlug(id: string, name: string | undefined, useNames: boolean): string {
  const suffix = idSuffix(id);
  if (!useNames || !name) return suffix;
  const stem = slugifyName(name);
  return stem ? `${stem}-${suffix}` : suffix;
}

export function personSlug(person: { id: string; name?: string }, useNames = true): string {
  return entitySlug(person.id, person.name, useNames);
}

export function fileSlug(file: { id: string; name?: string }, useNames = true): string {
  return entitySlug(file.id, file.name, useNames);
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

/** Resolves a person or file from a path segment by exact ID or stable suffix. */
export function findBySlug<T extends { id: string; name?: string }>(
  items: readonly T[],
  segment: string | undefined
): T | undefined {
  if (!segment) return undefined;
  const decoded = decodeSegment(segment);
  const exact = items.find((item) => item.id === decoded);
  if (exact) return exact;
  const suffix = extractSuffix(decoded);
  if (!suffix) return undefined;
  const matches = items.filter((item) => idSuffix(item.id) === suffix);
  if (matches.length <= 1) return matches[0];
  const lowered = decoded.toLowerCase();
  return matches.find((item) => entitySlug(item.id, item.name, true) === lowered) ?? matches[0];
}

/** Shortens UUID and long hex job IDs to an 8-character lowercase hex key; leaves already-short IDs intact. */
export function shortJobId(id: string): string {
  if (UUID_PATTERN.test(id) || LONG_JOB_HEX.test(id)) return id.slice(0, 8).toLowerCase();
  return id;
}

export function isShortJobSlug(segment: string): boolean {
  return SHORT_JOB_HEX.test(segment);
}

const knownShortJobs = new Map<string, string>();
const JOB_CACHE_KEY = "wgse-next-job-ids";
const MAX_CACHED_JOBS = 64;

function loadCachedJobId(short: string): string | undefined {
  const key = short.toLowerCase();
  const cached = knownShortJobs.get(key);
  if (cached) return cached;
  try {
    const raw = sessionStorage.getItem(JOB_CACHE_KEY);
    if (!raw) return undefined;
    const parsed: unknown = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const value = (parsed as Record<string, unknown>)[key];
      if (typeof value === "string") {
        knownShortJobs.set(key, value);
        return value;
      }
    }
  } catch {
    /* sessionStorage unavailable in Node tests or restricted environments. */
  }
  return undefined;
}

export function rememberShortJobId(id: string): string {
  const short = shortJobId(id);
  if (short !== id) {
    knownShortJobs.set(short, id);
    if (knownShortJobs.size > MAX_CACHED_JOBS) {
      const oldest = knownShortJobs.keys().next().value;
      if (oldest) knownShortJobs.delete(oldest);
    }
    try {
      sessionStorage.setItem(JOB_CACHE_KEY, JSON.stringify(Object.fromEntries(knownShortJobs)));
    } catch {
      /* In-memory only. */
    }
  }
  return short;
}

/** Resolves a job slug from known jobs or the current tab's cache, returning undefined if not loaded yet. */
export function resolveJobId(segment: string, jobs: Iterable<{ id: string }>): string | undefined {
  const list = [...jobs];
  const exact = list.find((job) => job.id === segment);
  if (exact) return exact.id;
  if (isShortJobSlug(segment)) {
    const key = segment.toLowerCase();
    const matched = list.find((job) => shortJobId(job.id) === key || job.id.toLowerCase().startsWith(key));
    if (matched) return matched.id;
    return loadCachedJobId(key);
  }
  return segment;
}
