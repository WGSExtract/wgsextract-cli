import { localPath } from "../../guided/operations.ts";
import { active, type Job } from "../../jobs/api.ts";
import { pathKey } from "../../jobs/subjects.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { sampleSex } from "../../sample-sex.ts";
import type { Params } from "../../tools/schema.ts";
import { fileIssue, isAlignment, isDfasta, isGeneratedFile, isVariant } from "./model.ts";

export const SAMPLE_DETECT_SEX_OP = "sample/detect-sex";

const attemptedAutoDetect = new Set<string>();

function candidateTier(file: GenomeFile): number | undefined {
  if (file.status !== "ready" || file.compressed_copy_id) return undefined;
  if (!file.path || !localPath(file.path)) return undefined;
  if (file.tag === "FASTQ" || file.tag === "unknown") return undefined;

  if (isAlignment(file)) {
    if (fileIssue(file)) return undefined;
    if (file.readiness?.catalog_reference === "missing") return undefined;
    return 0;
  }
  if (file.tag === "RAW") {
    return 1;
  }
  if (isVariant(file)) {
    if (fileIssue(file) || file.readiness?.plain_vcf) return undefined;
    return 2;
  }
  if (isDfasta(file)) {
    return 3;
  }
  return undefined;
}

/**
 * Pick the fastest best local inspectable file for quick sample sex screening:
 * indexed BAM/CRAM, then microarray raw file, then indexed VCF, then dFASTA.
 * Never selects online-only, in-progress, unindexed, or FASTQ files.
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
 * on opening their page: true only when no supported observed or declared sex
 * is already known.
 */
export function needsAutoSexDetection(person: Person): boolean {
  const fact = sampleSex(person);
  if (!fact) return true;
  if (fact.declared) return false;
  if (
    (fact.value === "Male" || fact.value === "Female") &&
    (fact.confidence === "high" || fact.confidence === "medium")
  ) {
    return false;
  }
  return true;
}

/** Deduplication key combining person, candidate identity and file version/stamp. */
export function sexDetectAttemptKey(personId: string, file: GenomeFile): string {
  const stamp = file.generation ?? file.selection?.file_version ?? String(file.size_gb);
  return `${personId}\0${file.id}\0${file.path ? pathKey(file.path) : ""}\0${stamp}`;
}

export function hasAttemptedAutoSexDetect(key: string): boolean {
  return attemptedAutoDetect.has(key);
}

export function markAutoSexDetectAttempted(key: string): void {
  attemptedAutoDetect.add(key);
}

export function resetAutoSexDetectAttempts(): void {
  attemptedAutoDetect.clear();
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
