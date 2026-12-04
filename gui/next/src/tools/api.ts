import type { InputSchema, Params } from "./schema.ts";

export interface Operation {
  op: string;
  kind: "job" | "query";
  summary: string;
  destructive?: boolean;
}

export interface Description extends Operation {
  params: InputSchema;
}

export interface Estimate {
  ready: boolean;
  diagnostics: Array<{ code: string; message: string; repair_op?: string }>;
  steps: string[];
  output_bytes: number | null;
  temp_bytes: number | null;
  memory_bytes: number | null;
  download_bytes: number | null;
  uncertainty: string[];
}

export interface Capabilities {
  architecture: string | null;
  logical_cpus: number | null;
  memory_bytes: number | null;
  gpu: string | null;
}

export class ApiError extends Error {
  readonly code: string;
  readonly status: number;
  constructor(status: number, code: string, message: string) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

async function request<T>(path: string, signal?: AbortSignal, body?: unknown, id?: string): Promise<T> {
  const token = (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
    ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content;
  const headers = new Headers();
  if (token) headers.set("x-gfc-token", token);
  if (body !== undefined) headers.set("content-type", "application/json");
  if (id) headers.set("X-WGSE-Job-ID", id);
  const response = await fetch(`/v1/${path}`, {
    method: body === undefined ? "GET" : "POST", redirect: "error", cache: "no-store",
    headers, signal, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const details: { error?: { code?: string; message?: string } } = await response.json().catch(() => ({}));
    throw new ApiError(response.status, details.error?.code ?? "request_failed", details.error?.message ?? "Could not reach the operation.");
  }
  return await response.json() as T;
}

const opPath = (op: string) => `ops/${op.split("/").map(encodeURIComponent).join("/")}`;
export const readOperations = (signal: AbortSignal) => request<{ ops: Operation[] }>("ops", signal);
export const describe = (op: string, signal: AbortSignal) => request<Description>(opPath(op), signal);
export const system = (signal: AbortSignal) => request<Capabilities>("system", signal);
export const estimate = (op: string, params: Params, signal: AbortSignal) => request<Estimate>("estimate", signal, { op, params });
export const start = (op: string, params: Params, id: string, signal?: AbortSignal) =>
  request<{ id: string }>(opPath(op), signal, params, id);
export const lookupJob = (id: string, signal?: AbortSignal) =>
  request<{ id: string; op: string; status: string }>(`jobs/${encodeURIComponent(id)}`, signal);

export function newJobId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
