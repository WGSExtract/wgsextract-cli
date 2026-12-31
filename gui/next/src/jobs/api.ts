import type { ResultWarningRecord } from "../../../app/shared/generated/result-records.ts";
import type {
  Job as ServerJob,
  JobDetail as ServerJobDetail,
  JobError as ServerJobError,
  JobInputs as ServerJobInputs,
  JobInvocation,
  JobProgress as Progress,
  JobQueue as ServerJobQueue,
  OnlineOnlyDisclosure,
} from "../../../app/shared/generated/server-transport.ts";
import {
  DEFAULT_REQUEST_TIMEOUT_MS,
  DesktopApiError,
  checkDesktopResponse,
  desktopFetch,
  desktopJson,
  desktopRequest,
  notifyUnauthorized,
  readOnlineOnlyDisclosure,
  type DesktopProblem,
} from "../desktop-api.ts";
import type { CoverageOutcome } from "../coverage/model.ts";
import type { Estimate } from "../tools/api.ts";
import type { DownloadConsent } from "./consent.ts";
import { jobTimestamp } from "./format.ts";
import {
  appendLogChunk,
  isCompatibleAppendGeneration,
  parseContentRangeTotal,
  parseLogGeneration,
  readLogSnapshot,
  type LogSnapshot,
} from "./log.ts";
import { streamServerEventsOnce } from "../server-events.ts";

export { readOnlineOnlyDisclosure };

export type JobStatus = ServerJob["status"];
export type { JobInvocation, OnlineOnlyDisclosure, Progress };

export interface HistoryRemovalRequest {
  mode: "single" | "selected" | "all";
  ids: string[];
  title?: string;
}

export interface JobOutput {
  path: string;
  kind?: string;
  role?: string;
  size_bytes?: number;
  label?: string;
  metrics?: { format?: string; locus?: string };
}

export interface SavedOutput {
  receipt?: string;
  outputIndex?: number;
  name: string;
  kind?: string;
  role?: string;
  size_bytes?: number;
  label?: string;
  format?: string;
  viewable?: boolean;
  state?: "available" | "missing" | "changed" | "denied" | "not_saved";
}

export interface SavedSource {
  id: string;
  name: string;
  receipt: string;
}

export interface JobProvenance {
  version?: string;
  elapsed_s?: number;
  tools?: Record<string, string>;
  reference?: { path?: string; build?: string };
  params?: Record<string, unknown>;
}

export type Diagnostic = Omit<ServerJobError, "code"> & { code?: string };

/** `?detail=1` list rows (`JobDetail`) carry these; single-job reads (`Job`) leave them out. */
type ServerJobDetailOnly = Pick<
  ServerJobDetail,
  "supports_step_resume" | "output_count" | "warning_count" | "analysis_key" | "reference_download"
>;

export interface Job
  extends
    Omit<
      ServerJob,
      | "kind"
      | "inputs"
      | "queue"
      | "error"
      | "result"
      | "destructive"
      | "y_sex_override"
      | "batch_member"
      | "review_download"
    >,
    Partial<ServerJobDetailOnly> {
  kind?: ServerJob["kind"];
  destructive?: boolean;
  y_sex_override?: boolean;
  batch_member?: boolean;
  review_download?: boolean;
  inputs?: Omit<ServerJobInputs, "sample_selected"> & { sample_selected?: boolean };
  queue?: Partial<Omit<ServerJobQueue, "reason">> & { reason?: string; eta_s?: number };
  error?: Diagnostic;
  result?: {
    inputs?: JobOutput[];
    details?: Record<string, unknown>;
    outputs?: JobOutput[];
    warnings?: (Diagnostic & Partial<Pick<ResultWarningRecord, "details">>)[];
    error?: Diagnostic;
    metrics?: Record<string, unknown>;
    provenance?: JobProvenance;
  };
}

export type ProgressUpdate = Progress & { seq?: number };
export type StreamUpdate =
  { type: "progress"; progress: ProgressUpdate } | { type: "status"; status: JobStatus | "cancelling" };
/** ``removed`` reports that a job left the job list, for example after another window removed its history. */
export type GlobalStreamUpdate = (StreamUpdate | { type: "removed" }) & {
  jobId: string;
  op?: string;
  seq?: number;
  time?: string;
};

export function active(job: Job) {
  return job.status === "running" || job.status === "queued";
}

const backgroundProbeOps = new Set([
  "ref/status",
  "ref/list",
  "data/status",
  "data/list",
  "data/recheck",
  "tools/list",
  "tools/check",
  "library/examples/list",
  "library/list",
  "library/show",
  "library/scan",
]);
const userSurfaces = new Set(["tools", "person", "library", "guided", "references", "batch"]);

export function isBackgroundProbe(job: Job) {
  if (job.origin?.surface === "automatic") return true;
  if (job.origin && userSurfaces.has(job.origin.surface)) return false;
  if (backgroundProbeOps.has(job.op)) return job.recipe_selector !== "dense-sa";
  return job.kind === "query" && !job.inputs?.paths?.length;
}

export function userJobs(jobs: Iterable<Job>) {
  return [...jobs].filter((job) => !isBackgroundProbe(job));
}

export function backgroundJobs(jobs: Iterable<Job>) {
  return [...jobs]
    .filter(isBackgroundProbe)
    .sort((a, b) => (b.finished ?? b.created).localeCompare(a.finished ?? a.created));
}

export function fraction(progress: Progress | undefined) {
  // The initial job-wide zero is a boundary, not a measured total.
  const value = progress?.stage === "start" ? undefined : progress?.fraction;
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1 ? value : undefined;
}

function classifyJobAttention(jobs: Job[], dismissed: ReadonlySet<string>) {
  const ordered = [...jobs].sort((a, b) => a.created.localeCompare(b.created));
  const handled = new Set(jobs.flatMap((job) => (job.rerun_of ? [job.rerun_of] : [])));
  const byID = new Map(jobs.map((job) => [job.id, job]));
  const resolved = new Set<string>();
  const latestSuccess = new Map<string, Job>();
  for (const job of ordered) {
    if (job.status !== "succeeded") continue;
    if (job.analysis_key) latestSuccess.set(`${job.op}:${job.analysis_key}`, job);
    for (let id = job.rerun_of; id && !resolved.has(id); id = byID.get(id)?.rerun_of) resolved.add(id);
  }
  for (const job of ordered) {
    const later = job.analysis_key && latestSuccess.get(`${job.op}:${job.analysis_key}`);
    if (later && later.created > job.created) resolved.add(job.id);
  }
  const needsAttention = (job: Job) =>
    (job.status === "failed" || job.status === "interrupted") &&
    !handled.has(job.id) &&
    !resolved.has(job.id) &&
    !dismissed.has(job.id);
  return { ordered, resolved, needsAttention };
}

/** Sidebar attention does not need the finished-history projection or its timestamp sort. */
export function jobsNeedingAttention(jobs: Job[], dismissed: ReadonlySet<string> = new Set()) {
  const { ordered, needsAttention } = classifyJobAttention(jobs, dismissed);
  return ordered.filter(needsAttention).reverse();
}

export function groupJobs(jobs: Job[], dismissed: ReadonlySet<string> = new Set()) {
  const { ordered, resolved, needsAttention } = classifyJobAttention(jobs, dismissed);
  const analysis = ordered.filter((job) => job.lane !== "download");
  const downloads = ordered.filter((job) => job.lane === "download");
  return {
    resolved,
    running: analysis.filter((job) => job.status === "running"),
    queued: analysis.filter((job) => job.status === "queued"),
    downloads: downloads.filter(active),
    attention: ordered.filter(needsAttention).reverse(),
    history: ordered
      .filter((job) => !active(job) && !needsAttention(job))
      .sort((a, b) => {
        const ta = jobTimestamp(a);
        const tb = jobTimestamp(b);
        const msA = ta ? Date.parse(ta) : Number.NaN;
        const msB = tb ? Date.parse(tb) : Number.NaN;
        const validA = Number.isFinite(msA);
        const validB = Number.isFinite(msB);
        if (validA && validB) return msA - msB;
        if (validA !== validB) return validA ? 1 : -1;
        return (ta ?? a.created).localeCompare(tb ?? b.created);
      })
      .reverse(),
  };
}

/** Approves a rerun's online-only files: the disclosure's digest, absent from older CLIs. */
export interface OnlineOnlyApproval {
  digest?: string;
}

export class JobRequestError extends DesktopApiError {
  constructor(
    status: number,
    code?: string,
    consent?: DownloadConsent,
    message?: string,
    onlineOnly?: OnlineOnlyDisclosure,
    problem?: DesktopProblem
  ) {
    super(status, {
      ...problem,
      code,
      consent,
      message: message ?? `Job request failed: ${status}`,
      onlineOnly,
    });
  }
}

export function onlineOnlyName(_message: string | undefined, fallback: string, files?: readonly string[]) {
  return files?.length ? files.join(", ") : fallback;
}

export function jobMayHaveStarted(error: unknown) {
  if (!(error instanceof JobRequestError)) return true;
  if (error.code === "job_id_in_use") return true;
  if (
    error.status === 503 &&
    ["job_server_unavailable", "job_server_restarting", "busy", "stopping"].includes(error.code ?? "")
  )
    return false;
  return error.status >= 500 && !["job_rerun_unsupported", "job_rerun_unavailable"].includes(error.code ?? "");
}

export const STREAM_HEADER_TIMEOUT_MS = 20_000;
export const STREAM_HEARTBEAT_TIMEOUT_MS = 45_000;

export interface StreamTimeouts {
  headerMs?: number;
  heartbeatMs?: number;
}

export function createJobsApi(
  demo: boolean,
  getToken: () => string,
  onUnauthorized?: () => void,
  streamTimeouts?: StreamTimeouts
) {
  const root = demo ? "/v1/jobs" : "/api/next/jobs";
  const path = (id: string) => `/${encodeURIComponent(id)}`;
  const headerTimeoutMs = streamTimeouts?.headerMs ?? STREAM_HEADER_TIMEOUT_MS;
  const heartbeatTimeoutMs = streamTimeouts?.heartbeatMs ?? STREAM_HEARTBEAT_TIMEOUT_MS;
  const responseOptions = { onUnauthorized, errorFromProblem: jobError };

  function alternate(id: string, outdir: string, signal?: AbortSignal, jobId?: string) {
    return desktopRequest(`/v1/jobs${path(id)}/alternate-output${jobId ? "" : "?check=1"}`, {
      ...responseOptions,
      method: "POST",
      headers: jobId ? { "x-wgse-job-id": jobId } : undefined,
      signal,
      json: { outdir },
      // Check and submit both use jobs.DefaultPreflightTimeout; keep receipt recovery bounded.
      timeoutMs: 30_000,
    });
  }

  function send(suffix: string, method: string, signal?: AbortSignal) {
    return desktopRequest(`${root}${suffix}`, {
      ...responseOptions,
      method,
      signal,
      token: demo ? false : getToken(),
      headers: method === "POST" ? { "content-type": "application/json" } : undefined,
    });
  }

  let lastComplete = false;
  let lastUnchanged = false;
  let lastListed: Job[] | undefined;
  const listCache = new Map<string, { etag: string; jobs: Job[]; complete: boolean }>();

  function resolveFullLogUrl(id: string, response: Response, previousUrl?: string): string | undefined {
    const full = response.headers.get("x-wgse-full-log");
    const grantPath = `/next-job-log${path(id)}/`;
    if (full && full.startsWith(grantPath) && /^[A-Za-z0-9_-]{43}$/.test(full.slice(grantPath.length))) {
      return full;
    }
    return previousUrl ?? (demo ? `${root}${path(id)}/log?tail=0` : undefined);
  }

  return {
    async list(signal: AbortSignal, connect: boolean): Promise<Job[]> {
      const suffix = connect && !demo ? "?detail=1&connect=1" : "?detail=1";
      const cached = listCache.get(suffix);
      const response = await desktopFetch(`${root}${suffix}`, {
        method: "GET",
        signal,
        token: demo ? false : getToken(),
        timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
        headers: cached?.etag ? { "if-none-match": cached.etag } : undefined,
      });
      if (response.status === 304 && cached) {
        lastComplete = cached.complete;
        // A 304 for one URL may differ from the last snapshot returned by the other.
        lastUnchanged = lastListed === cached.jobs;
        lastListed = cached.jobs;
        return cached.jobs;
      }
      await checkDesktopResponse(response, responseOptions);
      const data = await desktopJson<{ jobs: Job[]; complete?: boolean }>(response);
      lastComplete = data.complete === true;
      lastUnchanged = false;
      lastListed = data.jobs;
      const etag = response.headers.get("etag");
      if (etag) {
        listCache.set(suffix, { etag, jobs: data.jobs, complete: lastComplete });
      } else {
        listCache.delete(suffix);
      }
      return data.jobs;
    },
    lastListComplete(): boolean {
      return lastComplete;
    },
    lastListUnchanged(): boolean {
      return lastUnchanged;
    },
    async get(id: string, signal: AbortSignal): Promise<Job> {
      return desktopJson<Job>(await send(path(id) + (demo ? "" : "?connect=1"), "GET", signal));
    },
    async coverage(id: string, signal: AbortSignal): Promise<CoverageOutcome> {
      return desktopJson(await send(`${path(id)}/coverage`, "GET", signal));
    },
    async relatedness(id: string, signal: AbortSignal): Promise<{ pairs?: string; samples?: string }> {
      return desktopJson(await send(`${path(id)}/relatedness`, "GET", signal));
    },
    async sharedDna(id: string, signal: AbortSignal): Promise<{ segments?: string; summary?: unknown }> {
      return desktopJson(await send(`${path(id)}/segments`, "GET", signal));
    },
    async outputs(
      id: string,
      signal: AbortSignal
    ): Promise<{ files: SavedOutput[]; source?: SavedSource; folderReceipt?: string }> {
      return desktopJson(await send(`${path(id)}/outputs`, "GET", signal));
    },
    async provenance(id: string, signal: AbortSignal): Promise<JobProvenance | null> {
      if (demo) {
        const data = await desktopJson<{ result?: { provenance?: JobProvenance } }>(
          await send(`${path(id)}?full=1`, "GET", signal)
        );
        return data.result?.provenance ?? null;
      }
      const data = await desktopJson<{ provenance: JobProvenance | null }>(
        await send(`${path(id)}/provenance`, "GET", signal)
      );
      return data.provenance;
    },
    async reveal(id: string, receipt: string, signal: AbortSignal): Promise<void> {
      await send(`${path(id)}/outputs/${encodeURIComponent(receipt)}/reveal`, "POST", signal);
    },
    async reuseSource(id: string, receipt: string, signal: AbortSignal): Promise<{ path: string }> {
      return desktopJson(await send(`${path(id)}/source/${encodeURIComponent(receipt)}/reuse`, "POST", signal));
    },
    async checkAlternate(id: string, outdir: string, signal: AbortSignal): Promise<Estimate> {
      return desktopJson<Estimate>(await alternate(id, outdir, signal));
    },
    async startAlternate(id: string, outdir: string, jobId: string): Promise<Job> {
      return desktopJson<Job>(await alternate(id, outdir, undefined, jobId));
    },
    async log(id: string, signal: AbortSignal, previous?: LogSnapshot): Promise<LogSnapshot> {
      if (previous?.offset !== undefined && !demo) {
        const rangeResp = await desktopFetch(`${root}${path(id)}/log`, {
          method: "GET",
          signal,
          token: getToken(),
          timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
          headers: {
            range: `bytes=${previous.offset}-`,
            ...(previous.generation ? { "x-wgse-log-generation": previous.generation } : {}),
          },
        });
        if (rangeResp.status === 416) {
          await rangeResp.body?.cancel();
          const responseGen = parseLogGeneration(rangeResp);
          const generationChanged =
            previous.generation !== undefined && responseGen !== undefined && responseGen !== previous.generation;
          const total = parseContentRangeTotal(rangeResp.headers.get("content-range"));
          if (!generationChanged && (total === undefined || total >= previous.offset)) {
            return {
              ...previous,
              offset: previous.offset,
              generation: responseGen ?? previous.generation,
              unchanged: true,
              fullUrl: resolveFullLogUrl(id, rangeResp, previous.fullUrl),
            };
          }
          // File was truncated or rotated to a different generation; fall through to full snapshot.
        } else if (rangeResp.status === 206) {
          const chunk = await readLogSnapshot(rangeResp);
          const compatibleGeneration = isCompatibleAppendGeneration(
            previous.generation,
            chunk.generation,
            previous.offset,
            chunk.offset
          );
          if (compatibleGeneration) {
            const merged = chunk.truncated
              ? { text: chunk.text, truncated: true }
              : appendLogChunk(previous.text, chunk.text, previous.truncated);
            return {
              ...merged,
              offset: chunk.offset ?? previous.offset,
              generation: chunk.generation ?? previous.generation,
              unchanged: chunk.text.length === 0 && !chunk.truncated,
              fullUrl: resolveFullLogUrl(id, rangeResp, previous.fullUrl),
            };
          }
          // File rotated to an incompatible generation; fall through to full snapshot.
        } else if (rangeResp.ok) {
          const snapshot = await readLogSnapshot(rangeResp);
          const unchanged =
            snapshot.text === previous.text &&
            snapshot.truncated === previous.truncated &&
            snapshot.generation === previous.generation;
          return {
            ...snapshot,
            unchanged,
            fullUrl: resolveFullLogUrl(id, rangeResp, previous.fullUrl),
          };
        } else {
          await checkDesktopResponse(rangeResp, responseOptions);
        }
      }
      const response = await send(`${path(id)}/log${demo ? "?tail=200&max_bytes=262144" : ""}`, "GET", signal);
      const snapshot = await readLogSnapshot(response);
      const unchanged =
        previous !== undefined &&
        snapshot.text === previous.text &&
        snapshot.truncated === previous.truncated &&
        snapshot.generation === previous.generation;
      return { ...snapshot, unchanged, fullUrl: resolveFullLogUrl(id, response, previous?.fullUrl) };
    },
    async cancel(id: string) {
      return send(path(id), "DELETE");
    },
    async removeHistoryEntry(id: string): Promise<{ removed: string[] }> {
      const response = await desktopRequest(`/v1/job-history${path(id)}`, {
        ...responseOptions,
        method: "DELETE",
      });
      return desktopJson<{ removed: string[] }>(response);
    },
    async removeHistoryEntries(ids: readonly string[]): Promise<{ removed: string[] }> {
      const response = await desktopRequest("/v1/job-history/remove", {
        ...responseOptions,
        method: "POST",
        json: { ids },
      });
      return desktopJson<{ removed: string[] }>(response);
    },
    async rerun(
      id: string,
      resume: boolean,
      approval?: string,
      review = false,
      onlineOnly?: OnlineOnlyApproval
    ): Promise<Job> {
      const response = await desktopRequest(`/v1/jobs${path(id)}/rerun`, {
        ...responseOptions,
        method: "POST",
        json: {
          resume,
          approval,
          ...(review ? { review } : {}),
          ...(onlineOnly ? { allowOnlineOnly: true } : {}),
          ...(onlineOnly?.digest ? { onlineOnlyDigest: onlineOnly.digest } : {}),
        },
      });
      return desktopJson<Job>(response);
    },
    async followGlobal(
      signal: AbortSignal,
      update: (event: GlobalStreamUpdate) => void,
      onOpen?: () => void
    ): Promise<{ unsupported?: boolean }> {
      const result = await streamServerEventsOnce(
        `${root}/events`,
        (event, data, id) => {
          const decoded = decodeGlobalFrame(event, data, id);
          if (decoded) update(decoded);
        },
        {
          signal,
          headerTimeoutMs,
          heartbeatTimeoutMs,
          token: demo ? false : getToken(),
          onOpen,
          onUnauthorized: () => notifyUnauthorized(onUnauthorized),
        }
      );
      if (result.status === 404 || result.status === 405 || result.status === 501) {
        return { unsupported: true };
      }
      if (result.status < 200 || result.status >= 300) {
        throw new JobRequestError(result.status);
      }
      return {};
    },
    async follow(
      id: string,
      signal: AbortSignal,
      update: (event: StreamUpdate) => void,
      after?: number,
      onOpen?: () => void
    ) {
      const result = await streamServerEventsOnce(
        `${root}${path(id)}/events`,
        (event, data, frameId) => {
          const decoded = decodeFrame(event, data, frameId);
          if (decoded) update(decoded);
        },
        {
          signal,
          headerTimeoutMs,
          heartbeatTimeoutMs,
          token: demo ? false : getToken(),
          lastEventId: after !== undefined ? String(after) : undefined,
          onOpen,
          onUnauthorized: () => notifyUnauthorized(onUnauthorized),
        }
      );
      if (result.status < 200 || result.status >= 300) {
        throw new JobRequestError(result.status);
      }
    },
  };
}

function jobError(status: number, problem: DesktopProblem) {
  return new JobRequestError(status, problem.code, problem.consent, problem.message, problem.onlineOnly, problem);
}

export type JobsApi = ReturnType<typeof createJobsApi>;

const stepStatuses = new Set<NonNullable<Progress["step_status"]>>([
  "planned",
  "running",
  "skipped",
  "succeeded",
  "failed",
]);

function nonNegativeNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function positiveNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

function readStepStatus(value: unknown): Progress["step_status"] {
  return typeof value === "string" && stepStatuses.has(value as NonNullable<Progress["step_status"]>)
    ? (value as NonNullable<Progress["step_status"]>)
    : undefined;
}

function readWorkingCopy(value: unknown): Progress["working_copy"] {
  if (!value || typeof value !== "object") return undefined;
  const record = value as Record<string, unknown>;
  const bytes = nonNegativeNumber(record.bytes);
  const idleHours = nonNegativeNumber(record.idle_hours);
  return bytes !== undefined && idleHours !== undefined ? { bytes, idle_hours: idleHours } : undefined;
}

export function readProgress(value: unknown): Progress | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const record = value as Record<string, unknown>;
  const frac = nonNegativeNumber(record.fraction);
  const scope = record.fraction_scope;
  const entries: Progress = {
    stage: typeof record.stage === "string" ? record.stage : undefined,
    step: typeof record.step === "string" ? record.step : undefined,
    step_status: readStepStatus(record.step_status),
    message: typeof record.message === "string" ? record.message : undefined,
    fraction: frac !== undefined && frac <= 1 ? frac : undefined,
    fraction_scope: scope === "job" || scope === "step" ? scope : undefined,
    bytes_done: nonNegativeNumber(record.bytes_done),
    bytes_total: nonNegativeNumber(record.bytes_total),
    bytes_per_second: positiveNumber(record.bytes_per_second),
    eta_s: nonNegativeNumber(record.eta_s),
    working_copy: readWorkingCopy(record.working_copy),
  };
  return Object.fromEntries(Object.entries(entries).filter(([, entry]) => entry !== undefined));
}

function parseStreamStatus(value: unknown): (JobStatus | "cancelling") | undefined {
  switch (value) {
    case "queued":
    case "running":
    case "cancelling":
    case "succeeded":
    case "failed":
    case "cancelled":
    case "interrupted":
      return value;
    default:
      return undefined;
  }
}

function parseSeq(raw?: string): number | undefined {
  if (!raw) return undefined;
  const trimmed = raw.trim();
  const seq = /^\d+$/.test(trimmed) ? Number(trimmed) : NaN;
  return Number.isSafeInteger(seq) ? seq : undefined;
}

export function decodeFrame(event: string, data: string, id?: string): StreamUpdate | undefined {
  try {
    const parsed: unknown = JSON.parse(data);
    if (!parsed || typeof parsed !== "object") return;
    const seq = parseSeq(id);
    if (event === "progress") {
      const progress = readProgress(parsed);
      if (progress) return { type: event, progress: { ...progress, seq } };
    }
    if (event === "status" && "status" in parsed) {
      const status = parseStreamStatus(parsed.status);
      if (status) return { type: event, status };
    }
  } catch {
    /* An incomplete or malformed frame supplies no progress. */
  }
}

export function decodeGlobalFrame(event: string, data: string, id?: string): GlobalStreamUpdate | undefined {
  try {
    const parsed: unknown = JSON.parse(data);
    if (!parsed || typeof parsed !== "object") return;
    const record = parsed as Record<string, unknown>;
    const jobId = typeof record.job_id === "string" && record.job_id ? record.job_id : undefined;
    if (!jobId) return;
    const op = typeof record.op === "string" ? record.op : undefined;
    const seq =
      typeof record.seq === "number" && Number.isSafeInteger(record.seq) && record.seq >= 0 ? record.seq : parseSeq(id);
    const kind =
      event === "progress" || event === "status" || event === "removed"
        ? event
        : typeof record.type === "string"
          ? record.type
          : "";
    if (kind === "progress") {
      const progress = readProgress(record.progress ?? record);
      if (progress) return { jobId, op, seq, type: "progress", progress: { ...progress, seq } };
    }
    if (kind === "status") {
      const status = parseStreamStatus(record.status);
      const time =
        typeof record.time === "string" && Number.isFinite(Date.parse(record.time)) ? record.time : undefined;
      if (status) return { jobId, op, seq, type: "status", status, ...(time ? { time } : {}) };
    }
    if (kind === "removed") return { jobId, op, seq, type: "removed" };
  } catch {
    /* An incomplete or malformed frame supplies no progress. */
  }
}

export function decodeEvent(block: string): StreamUpdate | undefined {
  let event = "";
  let id: string | undefined;
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    if (line.startsWith("id:")) id = line.slice(3).trim();
    if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  return decodeFrame(event, data.join("\n"), id);
}
