import { request, type Parameters } from "./operations.ts";

type Status = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted";
export interface AncestryJob {
  id: string;
  status: Status;
  result?: { metrics?: Record<string, unknown>; details?: Record<string, unknown> };
}

export type AncestryRun =
  | { state: "pending" | "uncertain" }
  | { state: "rejected"; pathNotAllowed: boolean; field?: string; path?: string }
  | { state: "submitted"; id: string; job?: AncestryJob };

export const runKey = (op: string, params: Parameters | undefined) => JSON.stringify([op, params]);

const statuses = new Set<Status>(["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]);

export async function readJob(id: string, signal: AbortSignal): Promise<AncestryJob> {
  const value = (await request(`/v1/jobs/${encodeURIComponent(id)}`, { signal })) as AncestryJob | undefined;
  if (value?.id !== id || !statuses.has(value.status)) throw new Error("Missing job status");
  return value;
}

export function isTerminal(job: AncestryJob | undefined) {
  return job !== undefined && job.status !== "queued" && job.status !== "running";
}

export const runResult = (run: AncestryRun | undefined) =>
  run?.state === "submitted" && run.job?.status === "succeeded" ? run.job.result : undefined;
