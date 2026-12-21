import { localPath } from "../../guided/operations.ts";
import { active, type Job } from "../../jobs/api.ts";
import { pathKey } from "../../jobs/subjects.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { sampleSex } from "../../sample-sex.ts";
import type { ToolJob } from "../../tools/api.ts";
import type { Params } from "../../tools/schema.ts";
import { isAlignment, isCfasta, isGeneratedFile, isVariant } from "./model.ts";

export const SAMPLE_DETECT_SEX_OP = "library/facts/detect-sex";

const STORAGE_KEY = "wgse.next.autoSexDetectAttempts";
const MAX_STORED_ATTEMPTS = 256;
const attemptedAutoDetect = new Set<string>();

function readStoredAttempts(): Set<string> | null {
  try {
    const storage = globalThis.sessionStorage;
    if (!storage) return null;
    const raw = storage.getItem(STORAGE_KEY);
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((item): item is string => typeof item === "string"));
  } catch {
    return null;
  }
}

function writeStoredAttempts(keys: Set<string>): void {
  try {
    const storage = globalThis.sessionStorage;
    if (!storage) return;
    const trimmed = [...keys].slice(-MAX_STORED_ATTEMPTS);
    storage.setItem(STORAGE_KEY, JSON.stringify(trimmed));
  } catch {
    // Ignore storage errors (private browsing, quota, non-browser environments).
  }
}

const CFASTA_MAX_UNINDEXED_BYTES = 2 * 1024 * 1024;

function hasConfirmedIndex(file: GenomeFile): boolean {
  const r = file.readiness;
  return r?.index === "present" && !r.index_blocker;
}

function candidateTier(file: GenomeFile): number | undefined {
  if (file.status !== "ready" || file.compressed_copy_id) return undefined;
  if (!file.path || !localPath(file.path)) return undefined;
  if (file.tag === "FASTQ" || file.tag === "unknown") return undefined;

  if (isAlignment(file)) {
    if (!hasConfirmedIndex(file)) return undefined;
    if (file.readiness?.coordinate_sorted === false) return undefined;
    if (file.readiness?.catalog_reference === "missing") return undefined;
    return 0;
  }
  if (file.tag === "RAW") {
    return 1;
  }
  if (isVariant(file)) {
    if (!hasConfirmedIndex(file)) return undefined;
    if (
      file.readiness?.plain_vcf ||
      file.readiness?.quick_compress ||
      file.readiness?.quick_sort ||
      file.readiness?.variant_problem
    ) {
      return undefined;
    }
    return 2;
  }
  if (isCfasta(file)) {
    if (hasConfirmedIndex(file)) return 3;
    const compressed = /\.(?:gz|bgz)$/i.test(file.name);
    if (!compressed && file.size_gb * 1e9 <= CFASTA_MAX_UNINDEXED_BYTES) {
      return 3;
    }
    return undefined;
  }
  return undefined;
}

/**
 * Pick the fastest best local inspectable file for quick sample sex screening:
 * indexed BAM/CRAM, then microarray raw file, then indexed VCF, then cFASTA.
 * Checks detector index prerequisites directly (including generated files) and
 * never selects online-only, in-progress, unindexed, or FASTQ files.
 */
export function bestSexDetectionSource(person: Person): GenomeFile | undefined {
  let best: { file: GenomeFile; tier: number; generated: number; primary: number } | undefined;
  for (const file of person.files) {
    const tier = candidateTier(file);
    if (tier === undefined) continue;
    const generated = Number(isGeneratedFile(file));
    const primary = Number(Boolean(file.primary));
    if (
      !best ||
      tier < best.tier ||
      (tier === best.tier && generated < best.generated) ||
      (tier === best.tier && generated === best.generated && primary > best.primary)
    ) {
      best = { file, tier, generated, primary };
    }
  }
  return best?.file;
}

/**
 * Whether a person should automatically launch background sample sex detection
 * on opening their page: true ONLY when the displayed effective sex is Unknown.
 */
export function needsAutoSexDetection(person: Person): boolean {
  const fact = sampleSex(person);
  return !fact || fact.value === "Unknown";
}

/** Deduplication key combining person, candidate identity and file version/stamp. */
export function sexDetectAttemptKey(personId: string, file: GenomeFile): string {
  const stamp = file.generation ?? file.selection?.file_version ?? String(file.size_gb);
  return `${personId}\0${file.id}\0${file.path ? pathKey(file.path) : ""}\0${stamp}`;
}

export function hasAttemptedAutoSexDetect(key: string): boolean {
  if (attemptedAutoDetect.has(key)) return true;
  const stored = readStoredAttempts();
  if (stored?.has(key)) {
    attemptedAutoDetect.add(key);
    return true;
  }
  return false;
}

export function markAutoSexDetectAttempted(key: string): void {
  attemptedAutoDetect.add(key);
  const stored = readStoredAttempts();
  if (stored !== null) {
    stored.add(key);
    writeStoredAttempts(stored);
  }
}

export function resetAutoSexDetectAttempts(): void {
  attemptedAutoDetect.clear();
  try {
    globalThis.sessionStorage?.removeItem(STORAGE_KEY);
  } catch {
    // Ignore storage errors.
  }
}

export function sexDetectParams(file: GenomeFile): Params {
  const input = (file.path ?? "").trim();
  return file.tag === "RAW" ? { input, raw: true } : { input };
}

export function activeSexDetectJob(jobs: Iterable<Job>, inputPath: string): Job | undefined {
  const target = pathKey(inputPath);
  for (const job of jobs) {
    if (job.op !== SAMPLE_DETECT_SEX_OP || !active(job)) continue;
    if (job.inputs?.paths.some((path) => path && pathKey(path) === target)) {
      return job;
    }
  }
  return undefined;
}

/** Extract the observed sex value from a terminal library/facts/detect-sex job result. */
export function observedSexFromJobResult(result: ToolJob["result"]): string | undefined {
  if (!result) return undefined;
  const obs = result.details?.observed;
  if (obs && typeof obs === "object" && "value" in obs && typeof obs.value === "string") {
    return obs.value;
  }
  if (typeof result.metrics?.observed_sex === "string") {
    return result.metrics.observed_sex;
  }
  if (result.metrics?.declared !== true && typeof result.metrics?.sex === "string") {
    return result.metrics.sex;
  }
  return undefined;
}
