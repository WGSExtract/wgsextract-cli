import { ancestrySource, supportsLineage } from "../../guided/ancestry.ts";
import { localPath } from "../../guided/operations.ts";
import { active, type Job, type Progress } from "../../jobs/api.ts";
import type { SubmissionOrigin } from "../../jobs/origin.ts";
import { pathKey } from "../../jobs/subjects.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { ApiError, type Diagnostic, type Estimate, type PublicDownloadTarget } from "../../tools/api.ts";
import { repairOnlineOnlyFromEstimate, type RepairOnlineOnly } from "../../tools/inline-repair.ts";
import { downloadTarget } from "../../tools/public-data.ts";
import type { Params } from "../../tools/schema.ts";
import { fileIssue, isAlignment, isMicroarray } from "./model.ts";

export type PersonCalcOp =
  | "qc/coverage"
  | "microarray/identify"
  | "lineage/y"
  | "lineage/mt"
  | "ancestry/admixture"
  | "inspect"
  | "qc/fastqc"
  | "qc/vcf";

const PER_FILE_OPS: ReadonlySet<PersonCalcOp> = new Set([
  "qc/coverage",
  "microarray/identify",
  "inspect",
  "qc/fastqc",
  "qc/vcf",
]);

const ALIGNMENT_PATH_RE = /\.(?:bam|cram|sam)$/i;
const CFASTA_PATH_RE = /\.(?:fa|fasta|fna|cfa|bfa)(?:\.(?:gz|bgz))?$/i;
const HFASTA_PATH_RE = /\.hfna(?:\.(?:gz|bgz))?$/i;

export type PersonCalcOnlineOnly = RepairOnlineOnly;

export interface PersonCalcLaunchError {
  diagnostic?: Partial<Diagnostic>;
  diagnostics?: Diagnostic[];
  download?: PublicDownloadTarget;
  params?: Params;
  origin?: SubmissionOrigin;
  onlineOnly?: PersonCalcOnlineOnly;
  fallback: string;
  needsReferenceData: boolean;
  uncertain?: boolean;
}

const REFERENCE_DATA_ERROR_CODES = new Set([
  "analysis_data_missing",
  "public_data_missing",
  "download_network_blocked",
]);

function listedInReferenceData(target: PublicDownloadTarget | undefined, code: string | undefined): boolean {
  if (target) return target.kind === "resource" || (target.kind === "analysis" && target.id === "ancestry/admixture");
  return Boolean(code && REFERENCE_DATA_ERROR_CODES.has(code));
}

export function onlineOnlyFromPlan(
  plan: Pick<Estimate, "diagnostics" | "online_only_digest" | "online_only_references">,
  fallbackName: string,
  changed = false
): PersonCalcOnlineOnly | undefined {
  return repairOnlineOnlyFromEstimate(plan, fallbackName, changed);
}

export function personCalcParams(op: PersonCalcOp, inputPath: string, extraParams?: Params): Params {
  const input = inputPath.trim();
  if (op === "inspect") {
    if (ALIGNMENT_PATH_RE.test(input)) return { input, detailed: false, cache: false, ...(extraParams ?? {}) };
    if (HFASTA_PATH_RE.test(input)) return { input, detailed: true, ...(extraParams ?? {}) };
    if (CFASTA_PATH_RE.test(input)) return { input, detailed: false, ...(extraParams ?? {}) };
    return { input, ...(extraParams ?? {}) };
  }
  if (op === "qc/coverage") return { input };
  if (op === "qc/fastqc") return { input, ...(extraParams ?? {}) };
  if (op === "qc/vcf") return { vcf_input: input, engine: "bcftools" };
  if (op === "microarray/identify") return { input, detailed: true };
  return { input, download: false, network: "off" };
}

export function canCalculateCoverage(file: GenomeFile, installed: boolean, remote: boolean): boolean {
  return Boolean(
    installed && !remote && file.status === "ready" && !fileIssue(file) && file.path && localPath(file.path)
  );
}

export function canCalculateMicroarrayStats(file: GenomeFile, installed: boolean, remote: boolean): boolean {
  return Boolean(
    installed &&
    !remote &&
    isMicroarray(file) &&
    file.status === "ready" &&
    !fileIssue(file) &&
    file.path &&
    localPath(file.path)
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

export function calcLaunchKey(op: PersonCalcOp, scopeKey: string, inputPath?: string): string {
  if (PER_FILE_OPS.has(op) && inputPath) return `${op}:${pathKey(inputPath)}`;
  return inputPath ? `${op}:${scopeKey}:${pathKey(inputPath)}` : `${op}:${scopeKey}`;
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
    if (op === "qc/coverage" && job.recipe_selector === "quick") continue;
    if (options.trackedJobId && job.id === options.trackedJobId) return job;
    activeMatching.push(job);
  }
  if (!activeMatching.length) return undefined;
  const targetPath = options.filePath;
  if (PER_FILE_OPS.has(op)) {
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

export function classifyCalcPreflight(
  plan: Estimate,
  fallback: string,
  context?: { params?: Params; origin?: SubmissionOrigin; inputName?: string }
): PersonCalcLaunchError {
  const diagnostic = plan.diagnostics.find((item) => item.severity === "error") ?? plan.diagnostics[0];
  const download = downloadTarget(diagnostic);
  const needsReferenceData = listedInReferenceData(download, diagnostic?.code);
  const onlineOnly =
    diagnostic?.code === "input_online_only" ? onlineOnlyFromPlan(plan, context?.inputName ?? "", false) : undefined;
  return {
    diagnostic,
    diagnostics: plan.diagnostics,
    ...(download ? { download } : {}),
    ...(context?.params ? { params: context.params } : {}),
    ...(context?.origin ? { origin: context.origin } : {}),
    ...(onlineOnly ? { onlineOnly } : {}),
    fallback,
    needsReferenceData,
  };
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
  | { state: "starting"; op: PersonCalcOp; jobId?: string }
  | { state: "submitted"; op: PersonCalcOp; jobId: string; seenInStore: boolean }
  | { state: "uncertain"; op: PersonCalcOp; jobId: string; error: PersonCalcLaunchError; awaitingRefresh?: boolean }
  | { state: "error"; op: PersonCalcOp; error: PersonCalcLaunchError; retryJobId?: string };

/** Reuse an uncertain attempt's exact job ID on retry so daemon duplicate-ID
 *  handling protects against double-submitting a whole-genome calculation. */
export function nextCalcJobId(entry: PersonCalcLaunchEntry | undefined, allocate: () => string): string {
  if (entry?.state === "error" && entry.retryJobId) return entry.retryJobId;
  if (entry?.state === "uncertain") return entry.jobId;
  if (entry?.state === "starting" && entry.jobId) return entry.jobId;
  return allocate();
}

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
  const trackedJobId =
    entry?.state === "submitted" || entry?.state === "uncertain"
      ? entry.jobId
      : entry?.state === "error"
        ? entry.retryJobId
        : entry?.state === "starting"
          ? entry.jobId
          : undefined;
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

/** Reconcile a submitted, uncertain, or retry-tracked launch entry against the
 *  live jobs map. An uncertain attempt ID is never discarded after a single
 *  empty list refresh: if retry is offered, retryJobId retains the exact ID so
 *  both late visibility and retries stay bound to the original attempt. */
export function reconcileCalcEntry(
  entry: PersonCalcLaunchEntry,
  jobs: ReadonlyMap<string, Job>,
  options: {
    refreshed: boolean;
    disconnected: boolean;
    startFailedFallback: string;
  }
): ReconcileCalcResult {
  if (entry.state === "starting") {
    return { next: entry };
  }
  const trackedId = entry.state === "error" ? entry.retryJobId : entry.jobId;
  if (!trackedId) {
    return { next: entry };
  }
  const job = jobs.get(trackedId);
  if (!job) {
    if (entry.state === "submitted") {
      return { next: entry.seenInStore ? undefined : entry };
    }
    if (entry.state === "error") {
      return { next: entry };
    }
    // entry.state === "uncertain": stay locked while disconnected or before refresh completes.
    // Even after a connected empty refresh, preserve retryJobId so late visibility reconciles
    // and any retry resends the exact same ID to daemon duplicate-ID protection.
    if (options.refreshed && !options.disconnected) {
      return { next: { state: "error", op: entry.op, error: entry.error, retryJobId: entry.jobId } };
    }
    return { next: entry };
  }
  if (active(job)) {
    if (entry.state === "uncertain" || entry.state === "error") {
      return {
        next: { state: "submitted", op: entry.op, jobId: trackedId, seenInStore: true },
        submittedId: trackedId,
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
