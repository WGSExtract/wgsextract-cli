import { ancestrySource, supportsLineage } from "../../guided/ancestry.ts";
import { localPath } from "../../guided/operations.ts";
import { active, type Job, type Progress } from "../../jobs/api.ts";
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

export type PersonCalcLaunchEntry =
  | { state: "starting"; op: PersonCalcOp }
  | { state: "submitted"; op: PersonCalcOp; jobId: string; seenInStore: boolean }
  | { state: "uncertain"; op: PersonCalcOp; jobId: string; error: PersonCalcLaunchError; awaitingRefresh?: boolean }
  | { state: "error"; op: PersonCalcOp; error: PersonCalcLaunchError };

export interface PersonCalcState {
  starting: boolean;
  busy: boolean;
  job?: Job;
  jobId?: string;
  progress?: Progress;
  error?: PersonCalcLaunchError;
}

export function derivePersonCalcState(
  entry: PersonCalcLaunchEntry | undefined,
  op: PersonCalcOp,
  jobs: Iterable<Job>,
  options: {
    filePath?: string;
    person?: Person;
    progress?: (job: Job) => Progress | undefined;
  }
): PersonCalcState {
  const trackedJobId = entry?.state === "submitted" || entry?.state === "uncertain" ? entry.jobId : undefined;
  const job = findActiveCalcJob(jobs, op, {
    filePath: options.filePath,
    person: options.person,
    trackedJobId,
  });
  const starting = entry?.state === "starting";
  const uncertain = entry?.state === "uncertain" && !job;
  const jobId = job?.id ?? (entry?.state === "submitted" ? entry.jobId : undefined);
  const busy = Boolean(starting || job || jobId || uncertain);
  const error = uncertain ? entry.error : !busy && entry?.state === "error" ? entry.error : undefined;
  return {
    starting,
    busy,
    job,
    jobId,
    progress: job ? options.progress?.(job) : undefined,
    error,
  };
}

export interface ReconcileCalcResult {
  next: PersonCalcLaunchEntry | undefined;
  submittedId?: string;
  succeededId?: string;
}

/** Reconcile a submitted or uncertain launch entry against the live jobs map.
 *  An uncertain entry stays locked (preserving its exact jobId) until either
 *  that exact jobId appears in jobs, or a connected refresh confirms its absence. */
export function reconcileCalcEntry(
  entry: PersonCalcLaunchEntry,
  jobs: ReadonlyMap<string, Job>,
  options: {
    refreshed: boolean;
    disconnected: boolean;
    startFailedFallback: string;
  }
): ReconcileCalcResult {
  if (entry.state === "starting" || entry.state === "error") {
    return { next: entry };
  }
  const job = jobs.get(entry.jobId);
  if (!job) {
    if (entry.state === "submitted") {
      return { next: entry.seenInStore ? undefined : entry };
    }
    // entry.state === "uncertain": stay locked while disconnected or before refresh completes.
    if (options.refreshed && !options.disconnected) {
      return { next: { state: "error", op: entry.op, error: entry.error } };
    }
    return { next: entry };
  }
  if (active(job)) {
    if (entry.state === "uncertain") {
      return {
        next: { state: "submitted", op: entry.op, jobId: entry.jobId, seenInStore: true },
        submittedId: entry.jobId,
      };
    }
    return { next: entry.seenInStore ? entry : { ...entry, seenInStore: true } };
  }
  if (job.status === "succeeded") {
    return { next: undefined, succeededId: job.id };
  }
  if (job.status === "failed" || job.status === "interrupted") {
    return {
      next: {
        state: "error",
        op: entry.op,
        error: {
          diagnostic: job.error,
          fallback: options.startFailedFallback,
          needsReferenceData: Boolean(
            job.error?.code === "analysis_data_missing" || job.error?.code === "public_data_missing"
          ),
        },
      },
    };
  }
  return { next: undefined };
}
