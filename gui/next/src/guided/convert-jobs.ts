import { acceptsFastq, runFolder, type ConversionParameters } from "./convert.ts";
import { request, RequestError, startOperation, type Parameters } from "./operations.ts";

export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted";
const statuses: readonly string[] = ["queued", "running", "succeeded", "failed", "cancelled", "interrupted"];

export function isJobStatus(value: unknown): value is JobStatus {
  return typeof value === "string" && statuses.includes(value);
}

export type TrackConversion = (key: string, id: string, status?: JobStatus, scoped?: boolean) => void;

export type ConvertSubmission =
  | { state: "pending" }
  | { state: "uncertain"; id: string; params: ConversionParameters }
  | { state: "rejected"; code?: string; field?: string; path?: string }
  | { state: "submitted"; id: string; status?: JobStatus; statusUnavailable?: boolean; scoped?: boolean }
  | undefined;

export function isActive(status?: JobStatus) {
  return status === undefined || status === "queued" || status === "running";
}

export const runKey = (input: string, op: string) => JSON.stringify([input, op]);

export function makeJobId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = ((bytes[6] ?? 0) & 15) | 64;
  bytes[8] = ((bytes[8] ?? 0) & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

export function submitConversion(op: string, params: ConversionParameters, id: string) {
  return startOperation(op, conversionJobParams(op, params, id), id);
}

export function conversionJobParams(op: string, params: ConversionParameters, id: string): Parameters {
  const { input, outdir, ...options } = params;
  const to = typeof options.to === "string" ? options.to : undefined;
  return {
    ...(op === "reads/convert" && to === "ubam" && acceptsFastq(input) ? { r1: input } : { input }),
    ...(op === "reads/convert" && to === "fastq" ? { se: "unpaired.fastq.gz" } : {}),
    ...options,
    ...(outdir ? { outdir: runFolder(outdir, id) } : {}),
  };
}

export async function readConversionStatus(id: string, signal: AbortSignal): Promise<JobStatus> {
  return (await readJob(id, signal)).status;
}

export async function readJob(
  id: string,
  signal: AbortSignal
): Promise<Record<string, unknown> & { id: string; status: JobStatus }> {
  const value = await request(`/v1/jobs/${encodeURIComponent(id)}`, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]),
  });
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Missing job status");
  const record = value as Record<string, unknown>;
  if (record.id !== id || !isJobStatus(record.status)) throw new Error("Unexpected job receipt");
  return { ...record, id, status: record.status };
}

export function watchConversion(
  id: string,
  update: (status: JobStatus, snapshot: Awaited<ReturnType<typeof readJob>>) => void,
  fail: (missing: boolean) => void,
  retryTemporary = false
) {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  async function check() {
    try {
      const snapshot = await readJob(id, controller.signal);
      if (controller.signal.aborted) return;
      update(snapshot.status, snapshot);
      if (isActive(snapshot.status))
        timer = setTimeout(() => {
          void check();
        }, 2_000);
    } catch (error) {
      if (controller.signal.aborted) return;
      const missing = error instanceof RequestError && error.status === 404;
      fail(missing);
      if (retryTemporary && !missing)
        timer = setTimeout(() => {
          void check();
        }, 5_000);
    }
  }
  void check();
  return () => {
    controller.abort();
    clearTimeout(timer);
  };
}

export function createConversionTracker(
  conversions: Map<string, ConvertSubmission>,
  watchers: Map<string, () => void>,
  signal: AbortSignal,
  onSucceeded: (id: string) => void
) {
  const track: TrackConversion = (key, id, status, scoped) => {
    if (signal.aborted) return;
    watchers.get(key)?.();
    watchers.delete(key);
    conversions.set(key, { state: "submitted", id, status, scoped });
    if (status === "succeeded") onSucceeded(id);
    if (!isActive(status)) return;
    watchers.set(
      key,
      watchConversion(
        id,
        (next) => {
          conversions.set(key, { state: "submitted", id, status: next, scoped });
          if (!isActive(next)) watchers.delete(key);
          if (next === "succeeded") onSucceeded(id);
        },
        (missing) => {
          const submission = conversions.get(key);
          if (submission?.state === "submitted" && submission.id === id) {
            conversions.set(key, { ...submission, statusUnavailable: true });
          }
          if (missing) watchers.delete(key);
        },
        true
      )
    );
  };
  return track;
}

export function statusText(status?: JobStatus) {
  switch (status) {
    case "queued":
      return "Queued";
    case "running":
      return "Running";
    case "succeeded":
      return "Finished";
    case "failed":
      return "Failed";
    case "cancelled":
      return "Cancelled";
    case "interrupted":
      return "Interrupted";
    default:
      return "Submitted";
  }
}
