import { jobHref } from "../jobs/format.ts";
import { originHeader, type SubmissionOrigin } from "../jobs/origin.ts";

export type { Params as Parameters } from "../tools/schema.ts";
import type { InputSchema, Params as Parameters } from "../tools/schema.ts";

export function guidedRoute(route: string): { personId?: string } | undefined {
  const [task, personId, extra] = route.split("/");
  if (extra !== undefined || task !== "dna-test") return;
  return { personId };
}

export function localPath(value: string) {
  return localPathProblem(value) === undefined;
}

export function localPathProblem(value: string): "notLocal" | "parentComponent" | undefined {
  const path = value.trim();
  if (!/^(?:\/(?![/\\])|[a-z]:[/\\](?![/\\]))/i.test(path)) return "notLocal";
  // Collapsing a parent component could select a different file through a symlink.
  if (path.split(path.startsWith("/") ? "/" : /[/\\]/).includes("..")) return "parentComponent";
}

function headers(): Record<string, string> {
  const token =
    (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__ ??
    document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content;
  return token ? { "content-type": "application/json", "x-gfc-token": token } : { "content-type": "application/json" };
}

export class RequestError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly field?: string;
  readonly path?: string;

  constructor(status: number, code?: string, field?: string, path?: string) {
    super(`Request failed (${status})`);
    this.status = status;
    this.code = code;
    this.field = field;
    this.path = path;
  }
}

async function fetchResponse(path: string, init?: RequestInit): Promise<Response> {
  const requestHeaders = new Headers(init?.headers);
  for (const [name, value] of Object.entries(headers())) requestHeaders.set(name, value);
  const response = await fetch(path, { ...init, headers: requestHeaders, redirect: "error", cache: "no-store" });
  if (!response.ok) {
    const body = (await response.json().catch(() => undefined)) as
      { error?: { code?: unknown; field?: unknown; path?: unknown } } | undefined;
    const error = body?.error;
    throw new RequestError(
      response.status,
      typeof error?.code === "string" ? error.code : undefined,
      typeof error?.field === "string" ? error.field : undefined,
      typeof error?.path === "string" ? error.path : undefined
    );
  }
  return response;
}

export async function requestJson(path: string, init?: RequestInit): Promise<unknown> {
  return (await fetchResponse(path, init)).json();
}

export async function request(path: string, init?: RequestInit): Promise<unknown> {
  return (await fetchResponse(path, init)).json().catch(() => undefined);
}

export async function readJobLog(id: string, signal: AbortSignal) {
  return (await fetchResponse(`/v1/jobs/${encodeURIComponent(id)}/log?tail=50`, { signal })).text();
}

export async function operationSchema(op: string, signal: AbortSignal): Promise<InputSchema | undefined> {
  if (import.meta.env.DEV && !headers()["x-gfc-token"] && !__WGSE_MOCK_GUIDED__) return;
  try {
    const value = (await request(`/v1/ops/${op}`, { signal })) as { op?: string; params?: InputSchema } | undefined;
    if (value?.op === op && value.params?.properties) return value.params;
    throw new Error("Missing operation schema");
  } catch (error) {
    if (error instanceof RequestError && error.status === 404) return;
    throw error;
  }
}

export async function offersOperation(op: string, signal: AbortSignal): Promise<boolean> {
  return Boolean(await operationSchema(op, signal));
}

export async function startOperation(
  op: string,
  params: Parameters,
  jobId?: string,
  origin: SubmissionOrigin = { surface: "guided" }
): Promise<string> {
  const value = await request(`/v1/ops/${op}`, {
    method: "POST",
    body: JSON.stringify(params),
    headers: { "X-WGSE-Origin": originHeader(origin), ...(jobId ? { "X-WGSE-Job-ID": jobId } : {}) },
    signal: jobId ? AbortSignal.timeout(30_000) : undefined,
  });
  if (!value || typeof value !== "object" || !("id" in value) || typeof value.id !== "string" || !value.id) {
    throw new Error("Missing job ID");
  }
  return value.id;
}

export const jobLink = (id: string) => jobHref(id);
