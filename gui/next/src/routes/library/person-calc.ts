import { ancestrySource, supportsLineage } from "../../guided/ancestry.ts";
import { localPath } from "../../guided/operations.ts";
import { active, type Job } from "../../jobs/api.ts";
import { pathKey } from "../../jobs/subjects.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { ApiError, type Diagnostic, type Estimate } from "../../tools/api.ts";
import { downloadTarget } from "../../tools/public-data.ts";
import type { Params } from "../../tools/schema.ts";
import { fileIssue, isAlignment } from "./model.ts";

export type PersonCalcOp = "info/calculate-coverage" | "lineage/y" | "lineage/mt" | "ancestry/admixture";

export interface PersonCalcLaunchError {
  diagnostic?: Partial<Diagnostic>;
  fallback: string;
  needsReferenceData: boolean;
  uncertain?: boolean;
}

const REFERENCE_DATA_ERROR_CODES = new Set([
  "analysis_data_missing",
  "public_data_missing",
  "download_network_blocked",
]);

export function personCalcParams(op: PersonCalcOp, inputPath: string): Params {
  const input = inputPath.trim();
  if (op === "info/calculate-coverage") return { input };
  return { input, download: false, network: "off" };
}

export function canCalculateCoverage(file: GenomeFile, installed: boolean, remote: boolean): boolean {
  return Boolean(
    installed && !remote && file.status === "ready" && !fileIssue(file) && file.path && localPath(file.path)
  );
}

export function bestLineageSource(
  sources: readonly GenomeFile[],
  line: "y" | "mt",
  preferred?: GenomeFile
): GenomeFile | undefined {
  const eligible = sources.filter(
    (file) =>
      file.status === "ready" &&
      !fileIssue(file) &&
      Boolean(file.path && localPath(file.path) && supportsLineage(file.path, line))
  );
  if (!eligible.length) return undefined;
  if (preferred && eligible.includes(preferred)) return preferred;
  return eligible.find(isAlignment) ?? eligible[0];
}

export function bestAdmixtureSource(sources: readonly GenomeFile[], preferred?: GenomeFile): GenomeFile | undefined {
  const eligible = sources.filter(
    (file) =>
      file.status === "ready" &&
      !fileIssue(file) &&
      Boolean(file.path && localPath(file.path) && ancestrySource(file.path))
  );
  if (!eligible.length) return undefined;
  if (preferred && eligible.includes(preferred)) return preferred;
  return (
    eligible.find(isAlignment) ??
    eligible.find((file) => Boolean(file.path && ancestrySource(file.path) === "genome")) ??
    eligible[0]
  );
}

export function calcLaunchKey(op: PersonCalcOp, scopeKey: string): string {
  return `${op}:${scopeKey}`;
}

function jobMatchesPath(job: Job, targetPath: string): boolean {
  const target = pathKey(targetPath);
  return Boolean(job.inputs?.paths.some((path) => path && pathKey(path) === target));
}

function personFilePathKeys(person: Person): Set<string> {
  const keys = new Set<string>();
  for (const file of person.files) {
    const filePath = file.path ?? file.location;
    if (filePath) keys.add(pathKey(filePath));
  }
  return keys;
}

export function findActiveCalcJob(
  jobs: Iterable<Job>,
  op: PersonCalcOp,
  options: { filePath?: string; person?: Person; trackedJobId?: string }
): Job | undefined {
  const activeMatching: Job[] = [];
  for (const job of jobs) {
    if (job.op !== op || !active(job)) continue;
    if (options.trackedJobId && job.id === options.trackedJobId) return job;
    activeMatching.push(job);
  }
  if (!activeMatching.length) return undefined;
  const targetPath = options.filePath;
  if (op === "info/calculate-coverage") {
    if (!targetPath) return undefined;
    return activeMatching.find((job) => jobMatchesPath(job, targetPath));
  }
  if (targetPath) {
    const direct = activeMatching.find((job) => jobMatchesPath(job, targetPath));
    if (direct) return direct;
  }
  if (options.person) {
    const personKeys = personFilePathKeys(options.person);
    if (personKeys.size) {
      return activeMatching.find((job) =>
        Boolean(job.inputs?.paths.some((path) => path && personKeys.has(pathKey(path))))
      );
    }
  }
  return undefined;
}

export function classifyCalcPreflight(plan: Estimate, fallback: string): PersonCalcLaunchError {
  const diagnostic = plan.diagnostics.find((item) => item.severity === "error") ?? plan.diagnostics[0];
  const needsReferenceData = Boolean(
    diagnostic && (REFERENCE_DATA_ERROR_CODES.has(diagnostic.code) || downloadTarget(diagnostic))
  );
  return { diagnostic, fallback, needsReferenceData };
}

export function classifyCalcStartError(
  error: unknown,
  fallback: string,
  uncertainFallback: string
): PersonCalcLaunchError {
  if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
    return {
      diagnostic: { code: error.code, message: error.message },
      fallback,
      needsReferenceData: REFERENCE_DATA_ERROR_CODES.has(error.code),
    };
  }
  return {
    fallback: uncertainFallback,
    needsReferenceData: false,
    uncertain: true,
  };
}
