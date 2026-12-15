import type { InputSchema, Params } from "./schema.ts";
import { desktopFetch, desktopJson, desktopProblem } from "../desktop-api.ts";
import type { BrowseEntry, FolderListing, Location } from "../library-edit.ts";
import type { Person } from "../library.ts";
import {
  readOnlineOnlyDisclosure,
  type OnlineOnlyApproval,
  type OnlineOnlyDisclosure,
  type Progress,
} from "../jobs/api.ts";
import { originHeader, type SubmissionOrigin } from "../jobs/origin.ts";
import type { RepairHint } from "../repair.ts";

export interface Operation {
  op: string;
  kind: "job" | "query";
  summary: string;
  destructive?: boolean;
  certification?: string;
}

export interface Description extends Operation {
  params: InputSchema;
  command?: string;
}

export interface PublicDownloadTarget {
  kind: "analysis" | "resource" | "reference";
  id: string;
  label: string;
  options?: Record<string, string | boolean>;
}

export interface Diagnostic {
  code: string;
  field?: string;
  severity?: "error" | "warning";
  message: string;
  repair_op?: string;
  repair?: RepairHint;
  download?: PublicDownloadTarget;
  path?: string;
  tool?: string;
  environment?: string;
}

export interface Estimate {
  ready: boolean;
  diagnostics: Diagnostic[];
  steps: string[];
  output_bytes: number | null;
  temp_bytes: number | null;
  memory_bytes: number | null;
  download_bytes: number | null;
  threads?: number | null;
  wall_time_class?: "under_hour" | "one_to_four_hours" | "over_four_hours" | null;
  disk?: Array<{
    paths: string[];
    estimated_bytes: number | null;
    available_bytes: number | null;
    components: Record<string, number>;
  }> | null;
  uncertainty: string[];
  removal_targets?: string[];
  retains_combined_kit?: boolean;
  /** Approves exactly the online-only files this check named (#2375) and its `online_only_references`. */
  online_only_digest?: string;
  /** The folders or manifests that left the job's reference FASTA unconfirmed (#2411); absent from older CLIs. */
  online_only_references?: string[];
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
  readonly onlineOnly?: OnlineOnlyDisclosure;
  constructor(status: number, code: string, message: string, onlineOnly?: OnlineOnlyDisclosure) {
    super(message);
    this.code = code;
    this.status = status;
    this.onlineOnly = onlineOnly;
  }
}

async function request<T>(
  path: string,
  signal?: AbortSignal,
  body?: unknown,
  id?: string,
  origin?: SubmissionOrigin
): Promise<T> {
  const headers = new Headers();
  if (body !== undefined) headers.set("content-type", "application/json");
  if (id) headers.set("X-WGSE-Job-ID", id);
  if (origin) headers.set("X-WGSE-Origin", originHeader(origin));
  const response = await desktopFetch(`/v1/${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers,
    signal,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const { code, message, onlineOnly } = await desktopProblem(response);
    throw new ApiError(
      response.status,
      code ?? "request_failed",
      message ?? "Could not reach the operation.",
      readOnlineOnlyDisclosure(onlineOnly)
    );
  }
  return desktopJson<T>(response);
}

const opPath = (op: string) => `ops/${op.split("/").map(encodeURIComponent).join("/")}`;
export const readOperations = (signal: AbortSignal) => request<{ ops: Operation[] }>("ops", signal);
export const describe = (op: string, signal: AbortSignal) => request<Description>(opPath(op), signal);
export const system = (signal: AbortSignal) => request<Capabilities>("system", signal);
type PlannedRun = { id: string; origin: SubmissionOrigin };
export const estimate = (op: string, params: Params, signal: AbortSignal, run?: PlannedRun) =>
  request<Estimate>("estimate", signal, { op, params }, run?.id, run?.origin);
export const estimateCaller = (op: string, params: Params, signal: AbortSignal, run: PlannedRun) =>
  request<Estimate>("estimate?caller_checks=1", signal, { op, params }, run.id, run.origin);
export const start = (
  op: string,
  params: Params,
  id: string,
  signal?: AbortSignal,
  origin: SubmissionOrigin = { surface: "tools" },
  onlineOnly?: OnlineOnlyApproval
) => request<{ id: string }>(`${opPath(op)}${onlineOnlyQuery(onlineOnly)}`, signal, params, id, origin);

function onlineOnlyQuery(onlineOnly: OnlineOnlyApproval | undefined) {
  if (!onlineOnly) return "";
  const query = new URLSearchParams({ allow_online_only: "1" });
  if (onlineOnly.digest) query.set("online_only_digest", onlineOnly.digest);
  return `?${query}`;
}

export function toolOrigin(
  person: string | null,
  file: string | null,
  library: Person[] | undefined,
  selection: { person?: { name: string } }[],
  params: Params
): SubmissionOrigin {
  const selectedName = library?.find(({ id }) => id === person)?.name;
  const surface = person ? "person" : file ? "library" : "tools";
  const fields = [
    "input",
    "inputs",
    "vcf_input",
    "vcf_inputs",
    "input2",
    "r1",
    "r2",
    "proband",
    "mother",
    "father",
    "alignment",
    "gvcf",
  ];
  const paths = new Set(fields.flatMap((field) => params[field] ?? []));
  const matches = library?.filter(({ files }) => files.some(({ path }) => path && paths.has(path))) ?? [];
  const people = [
    ...(selectedName ? [selectedName] : []),
    ...matches.map(({ name }) => name),
    ...selection.flatMap(({ person }) => (person ? [person.name] : [])),
  ];
  return { surface, people };
}

export function toolStarter(
  op: string,
  person: string | null,
  file: string | null,
  library: Person[] | undefined,
  selection: { person?: { name: string } }[]
) {
  return (params: Params, id: string, onlineOnly?: OnlineOnlyApproval) =>
    start(op, params, id, undefined, toolOrigin(person, file, library, selection, params), onlineOnly);
}
type BatchMemberRequest = { id: string; params: Params };
type BatchRequest = { op: string; jobs: BatchMemberRequest[] } | { jobs: (BatchMemberRequest & { op: string })[] };
export const startAnalysisBatch = (batch: BatchRequest, signal: AbortSignal) =>
  request<{ ids: string[] }>("jobs/analysis-batch", signal, batch);
export interface ToolJob {
  id: string;
  op: string;
  status: string;
  y_sex_override?: boolean;
  started?: string;
  finished?: string;
  cancel_requested?: string;
  progress?: Progress;
  error?: { message?: string } | null;
  result?: {
    details?: Record<string, unknown>;
    metrics?: Record<string, unknown>;
    provenance?: { elapsed_s?: number; params?: Record<string, unknown> };
  } | null;
}
export const lookupJob = (id: string, signal?: AbortSignal) =>
  request<ToolJob>(`jobs/${encodeURIComponent(id)}`, signal);

export type PickerEntry = BrowseEntry & { absolute: string };
export const browsePicker = (location: Location | undefined, signal: AbortSignal, metadataOnly = false) => {
  const query = new URLSearchParams(
    location ? { root: location.root, path: location.path, picker: "1" } : { picker: "1" }
  );
  if (metadataOnly) query.set("files", "all");
  return request<Omit<FolderListing, "entries"> & { entries: PickerEntry[]; folder?: string }>(
    `browse?${query}`,
    signal
  );
};

export async function readArtifact<T>(
  id: string,
  kind: "report" | "variants",
  query: URLSearchParams,
  signal: AbortSignal,
  remote: boolean
) {
  const path = `jobs/${encodeURIComponent(id)}/${kind}?${query}`;
  if (!remote) return request<T>(path, signal);
  const response = await desktopFetch(`/api/next/${path}`, { signal });
  if (!response.ok) {
    await response.body?.cancel();
    throw new ApiError(response.status, "artifact_unavailable", "Could not read the saved artifact.");
  }
  return desktopJson<T>(response);
}

export function newJobId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = ((bytes[6] ?? 0) & 15) | 64;
  bytes[8] = ((bytes[8] ?? 0) & 63) | 128;
  const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
