import { desktopFetch, desktopJson } from "../desktop-api.ts";
import type { CoverageOutcome } from "../coverage/model.ts";
import type { RepairHint } from "../repair.ts";
import type { Estimate } from "../tools/api.ts";
import { readDownloadConsent, type DownloadConsent } from "./consent.ts";
import type { FailureAdvice } from "./failure-advice.ts";
import { jobTimestamp } from "./format.ts";
import type { JobOrigin } from "./origin.ts";
import { readLogSnapshot } from "./log.ts";
import type { WorkingCopyUsage } from "../working-copies.ts";

export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted";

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

export interface Progress {
  stage?: string;
  step?: string;
  step_status?: "planned" | "running" | "skipped" | "succeeded" | "failed";
  message?: string;
  fraction?: number;
  fraction_scope?: "job" | "step";
  bytes_done?: number;
  bytes_total?: number;
  bytes_per_second?: number;
  eta_s?: number;
  working_copy?: WorkingCopyUsage;
}

export interface Diagnostic {
  code?: string;
  kind?: string;
  message?: string;
  repair_op?: string;
  repair?: RepairHint;
}

export interface JobInvocation {
  argv: string[];
  shell: "posix" | "powershell";
  command: string;
}

export interface Job {
  id: string;
  op: string;
  status: JobStatus;
  destructive?: boolean;
  y_sex_override?: boolean;
  kind?: "job" | "query";
  lane?: "download";
  created: string;
  started?: string;
  finished?: string;
  progress?: Progress;
  working_copy?: WorkingCopyUsage;
  inputs?: { paths: string[]; sample_selected?: boolean };
  batch_member?: boolean;
  origin?: JobOrigin;
  failure?: FailureAdvice;
  queue?: {
    position?: number;
    reason?: string;
    blocking_job?: string;
    eta_s?: number;
  };
  error?: Diagnostic;
  cancel_requested?: string;
  supports_step_resume?: boolean;
  warning_count?: number;
  output_count?: number;
  recipe_selector?: string;
  rerun_of?: string;
  review_download?: boolean;
  analysis_key?: string;
  invocation?: JobInvocation;
  reference_download?: { code: string; library: string };
  result?: {
    inputs?: JobOutput[];
    details?: Record<string, unknown>;
    outputs?: JobOutput[];
    warnings?: Diagnostic[];
    error?: Diagnostic;
    metrics?: Record<string, unknown>;
  };
}

export type ProgressUpdate = Progress & { seq?: number };
type StreamUpdate =
  { type: "progress"; progress: ProgressUpdate } | { type: "status"; status: JobStatus | "cancelling" };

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
  "library/list",
  "library/show",
  "library/scan",
]);
const userSurfaces = new Set(["tools", "person", "library", "guided", "references", "batch"]);

export function isBackgroundProbe(job: Job) {
  if (job.origin?.surface === "automatic") return true;
  if (job.origin && userSurfaces.has(job.origin.surface)) return false;
  if (job.op === "library/examples") {
    if (
      job.lane === "download" ||
      job.destructive === true ||
      job.kind === "job" ||
      job.recipe_selector === "download" ||
      job.recipe_selector === "test-genome-install" ||
      job.recipe_selector === "test-genome-delete"
    ) {
      return false;
    }
    return true;
  }
  if (backgroundProbeOps.has(job.op)) return true;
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

export function groupJobs(jobs: Job[], dismissed: ReadonlySet<string> = new Set()) {
  const ordered = [...jobs].sort((a, b) => a.created.localeCompare(b.created));
  const analysis = ordered.filter((job) => job.lane !== "download");
  const downloads = ordered.filter((job) => job.lane === "download");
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

/**
 * The online-only files a 409 `file_online_only` named, the folders or manifests that left the job's reference
 * FASTA unconfirmed (none from older CLIs), and the digest that approves exactly them.
 */
export interface OnlineOnlyDisclosure {
  files: string[];
  references: string[];
  digest: string;
}

/** Approves a rerun's online-only files: the disclosure's digest, absent from older CLIs. */
export interface OnlineOnlyApproval {
  digest?: string;
}

export function readOnlineOnlyDisclosure(value: unknown): OnlineOnlyDisclosure | undefined {
  if (!value || typeof value !== "object" || !("files" in value) || !("digest" in value)) return;
  const { files, digest } = value;
  const references: unknown = "references" in value ? value.references : [];
  const names = (list: unknown): list is string[] =>
    Array.isArray(list) && list.every((name) => typeof name === "string");
  if (names(files) && names(references) && typeof digest === "string" && /^[a-f0-9]{64}$/.test(digest))
    return { files, references, digest };
}

export class JobRequestError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly consent?: DownloadConsent;
  readonly onlineOnly?: OnlineOnlyDisclosure;

  constructor(
    status: number,
    code?: string,
    consent?: DownloadConsent,
    message?: string,
    onlineOnly?: OnlineOnlyDisclosure
  ) {
    super(message ?? `Job request failed: ${status}`);
    this.status = status;
    this.code = code;
    this.consent = consent;
    this.onlineOnly = onlineOnly;
  }
}

export function onlineOnlyName(message: string | undefined, fallback: string, files?: readonly string[]) {
  if (files?.length) return files.join(", ");
  const match = message && /^Make (.+) available on this device first\.?$/.exec(message.trim());
  return match?.[1] || fallback;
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

  async function alternate(id: string, outdir: string, signal: AbortSignal, jobId?: string) {
    const response = await desktopFetch(`/v1/jobs${path(id)}/alternate-output${jobId ? "" : "?check=1"}`, {
      method: "POST",
      headers: { "content-type": "application/json", ...(jobId ? { "x-wgse-job-id": jobId } : {}) },
      signal,
      body: JSON.stringify({ outdir }),
    });
    return checked(response, onUnauthorized);
  }

  async function send(suffix: string, method: string, signal?: AbortSignal, lastEventId?: number) {
    const deadline = suffix.endsWith("/events") ? undefined : AbortSignal.timeout(20_000);
    const token = getToken();
    const response = await fetch(`${root}${suffix}`, {
      method,
      signal: signal && deadline ? AbortSignal.any([signal, deadline]) : (signal ?? deadline),
      redirect: "error",
      cache: "no-store",
      headers: {
        ...(!demo && token ? { "x-gfc-token": token } : {}),
        ...(method === "POST" ? { "content-type": "application/json" } : {}),
        ...(lastEventId !== undefined ? { "last-event-id": String(lastEventId) } : {}),
      },
    });
    return checked(response, onUnauthorized);
  }

  let lastComplete = false;

  return {
    async list(signal: AbortSignal, connect: boolean): Promise<Job[]> {
      const response = await send(connect && !demo ? "?detail=1&connect=1" : "?detail=1", "GET", signal);
      const data = await desktopJson<{ jobs: Job[]; complete?: boolean }>(response);
      lastComplete = data.complete === true;
      return data.jobs;
    },
    lastListComplete(): boolean {
      return lastComplete;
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
      return desktopJson<Job>(await alternate(id, outdir, AbortSignal.timeout(20_000), jobId));
    },
    async log(id: string, signal: AbortSignal) {
      const response = await send(`${path(id)}/log${demo ? "?tail=200&max_bytes=262144" : ""}`, "GET", signal);
      const full = response.headers.get("x-wgse-full-log");
      const grantPath = `/next-job-log${path(id)}/`;
      const fullUrl =
        full && full.startsWith(grantPath) && /^[A-Za-z0-9_-]{43}$/.test(full.slice(grantPath.length))
          ? full
          : demo
            ? `${root}${path(id)}/log?tail=0`
            : undefined;
      return { ...(await readLogSnapshot(response)), fullUrl };
    },
    async cancel(id: string) {
      return send(path(id), "DELETE");
    },
    async removeHistoryEntry(id: string): Promise<{ removed: string[] }> {
      const response = await desktopFetch(`/v1/job-history${path(id)}`, {
        method: "DELETE",
        signal: typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(20_000) : undefined,
      });
      return desktopJson<{ removed: string[] }>(await checked(response));
    },
    async removeHistoryEntries(ids: readonly string[]): Promise<{ removed: string[] }> {
      const response = await desktopFetch("/v1/job-history/remove", {
        method: "POST",
        headers: { "content-type": "application/json" },
        signal: typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(20_000) : undefined,
        body: JSON.stringify({ ids }),
      });
      return desktopJson<{ removed: string[] }>(await checked(response));
    },
    async rerun(
      id: string,
      resume: boolean,
      approval?: string,
      review = false,
      onlineOnly?: OnlineOnlyApproval
    ): Promise<Job> {
      const response = await desktopFetch(`/v1/jobs${path(id)}/rerun`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        signal: typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(20_000) : undefined,
        body: JSON.stringify({
          resume,
          approval,
          ...(review ? { review } : {}),
          ...(onlineOnly ? { allowOnlineOnly: true } : {}),
          ...(onlineOnly?.digest ? { onlineOnlyDigest: onlineOnly.digest } : {}),
        }),
      });
      return desktopJson<Job>(await checked(response));
    },
    async follow(
      id: string,
      signal: AbortSignal,
      update: (event: StreamUpdate) => void,
      after?: number,
      onOpen?: () => void
    ) {
      const streamController = new AbortController();
      const onCallerAbort = () => streamController.abort(signal.reason);
      if (signal.aborted) {
        streamController.abort(signal.reason);
      } else {
        signal.addEventListener("abort", onCallerAbort, { once: true });
      }
      let headerTimer: ReturnType<typeof setTimeout> | undefined;
      let heartbeatTimer: ReturnType<typeof setTimeout> | undefined;
      try {
        headerTimer = setTimeout(() => {
          streamController.abort(new Error("Job event stream timed out waiting for headers"));
        }, headerTimeoutMs);
        let response: Response;
        try {
          response = await send(`${path(id)}/events`, "GET", streamController.signal, after);
        } finally {
          clearTimeout(headerTimer);
          headerTimer = undefined;
        }
        if (!response.body) return;
        onOpen?.();
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = "";
        let stalledError: Error | undefined;
        const armHeartbeat = () => {
          clearTimeout(heartbeatTimer);
          heartbeatTimer = setTimeout(() => {
            stalledError = new Error("Job event stream stalled");
            streamController.abort(stalledError);
            void reader.cancel(stalledError).catch(() => undefined);
          }, heartbeatTimeoutMs);
        };
        try {
          for (;;) {
            armHeartbeat();
            const { value, done } = await reader.read();
            clearTimeout(heartbeatTimer);
            heartbeatTimer = undefined;
            if (stalledError) throw stalledError;
            if (done || streamController.signal.aborted) return;
            buffer += value;
            const blocks = buffer.split(/\r?\n\r?\n/);
            buffer = blocks.pop() ?? "";
            if (buffer.length > 256_000) throw new Error("Job event exceeded the stream limit");
            for (const block of blocks) {
              if (streamController.signal.aborted) return;
              const event = decodeEvent(block);
              if (event) update(event);
            }
          }
        } finally {
          clearTimeout(heartbeatTimer);
          heartbeatTimer = undefined;
          await reader.cancel().catch(() => undefined);
          reader.releaseLock();
        }
      } finally {
        clearTimeout(headerTimer);
        clearTimeout(heartbeatTimer);
        signal.removeEventListener("abort", onCallerAbort);
      }
    },
  };
}

async function checked(response: Response, onUnauthorized?: () => void) {
  if (!response.ok) {
    if (response.status === 401) onUnauthorized?.();
    const problem = (await response.json().catch(() => undefined)) as
      { error?: Diagnostic | string; code?: unknown; consent?: unknown; online_only?: unknown } | undefined;
    const nested = problem?.error && typeof problem.error === "object" ? problem.error : undefined;
    const flatMessage = typeof problem?.error === "string" ? problem.error : undefined;
    const flatCode = typeof problem?.code === "string" ? problem.code : undefined;
    throw new JobRequestError(
      response.status,
      nested?.code ?? flatCode,
      readDownloadConsent(problem?.consent),
      nested?.message ?? flatMessage,
      readOnlineOnlyDisclosure(problem?.online_only)
    );
  }
  return response;
}

export type JobsApi = ReturnType<typeof createJobsApi>;

export function readProgress(value: unknown): Progress | undefined {
  if (!value || typeof value !== "object") return undefined;
  const record = value as Record<string, unknown>;
  const rate = record.bytes_per_second;
  const bytes_per_second = typeof rate === "number" && Number.isFinite(rate) && rate > 0 ? rate : undefined;
  const progress: Progress = { ...(record as Progress) };
  if (bytes_per_second === undefined) {
    delete progress.bytes_per_second;
  } else {
    progress.bytes_per_second = bytes_per_second;
  }
  return progress;
}

export function decodeEvent(block: string): StreamUpdate | undefined {
  let event = "";
  let seq: number | undefined;
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    if (line.startsWith("id:") && /^\d+$/.test(line.slice(3).trim())) seq = Number(line.slice(3));
    if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  try {
    const parsed: unknown = JSON.parse(data.join("\n"));
    if (!parsed || typeof parsed !== "object") return;
    if (event === "progress") {
      const progress = readProgress(parsed);
      if (progress) return { type: event, progress: { ...progress, seq } };
    }
    if (event === "status" && "status" in parsed) {
      switch (parsed.status) {
        case "queued":
        case "running":
        case "cancelling":
        case "succeeded":
        case "failed":
        case "cancelled":
        case "interrupted":
          return { type: event, status: parsed.status };
      }
    }
  } catch {
    /* An incomplete or malformed frame supplies no progress. */
  }
}
