import { DesktopApiError, desktopFetch, desktopJson, desktopRequest } from "./desktop-api.ts";
import type { GenomeFile, Person, RootDiagnostic } from "./library.ts";

export interface Location {
  root: string;
  path: string;
}

export interface BrowseEntry extends Location {
  name: string;
  kind: string;
  file_version?: string;
  online_only?: boolean;
}

export function sameBrowseFile(left: BrowseEntry, right: BrowseEntry): boolean {
  // Overlapping roots return the same version for the same unchanged local file.
  return (
    (left.root === right.root && left.path === right.path) ||
    (left.file_version !== undefined && left.file_version === right.file_version)
  );
}

export interface FolderListing {
  entries: BrowseEntry[];
  truncated: boolean;
}

export interface SuggestionEvidence {
  person_id: string;
  confidence: "strong_similarity";
  shared_sites: number;
  chromosomes: number;
  relatedness: number;
  opposing_genotypes: number;
}

export interface LibrarySuggestion {
  status: "match" | "ambiguous" | "no_match" | "insufficient_data";
  reason: "unsupported_format" | "panel_unavailable" | "size_limit" | "time_limit" | "cancelled" | null;
  compared: number;
  matches: SuggestionEvidence[];
  incomplete: boolean;
}

export type ScanLayoutMode = "auto" | "single-tester" | "multi-tester" | "subfolders-per-tester";
export type ScanOriginMode = "auto" | "top-lab-subfolders-generated" | "mixed";

export interface ScanFile {
  id: number;
  path: string;
  name: string;
  role: string;
  origin: "lab" | "generated";
  size: number;
  folder: string;
  include: boolean;
  online_only?: boolean;
}

export interface ScanProposal {
  key: string;
  kind: "genome" | "microarray";
  name: string;
  sample_id: string;
  folder: string;
  include: boolean;
  lab_count: number;
  generated_count: number;
  existing?: string;
  existing_person_id?: string;
  merge_into_person_id?: string;
  files: ScanFile[];
}

export type ScanDepth = "quick" | "deep";

export interface ScanLimited {
  reason: "depth" | "entries" | "files";
  limit: number;
}

export interface ScanPlan {
  schema: string;
  scanned: string[];
  layout: ScanLayoutMode;
  origin_mode: ScanOriginMode;
  depth: ScanDepth;
  limited?: ScanLimited;
  skipped_links?: number;
  entries: ScanProposal[];
  singlets: ScanProposal[];
}

export interface DeepScan {
  scan_id: string;
  state: "running" | "done" | "cancelled" | "failed";
  progress: { folders: number; entries: number; files: number };
  plan?: ScanPlan;
  error?: { code: string; message: string };
}

export interface ImportItem {
  id: string;
  name: string;
  created: boolean;
  added: string[];
}

export type LibraryAction =
  | { kind: "person"; person: Person }
  | { kind: "remove_person"; person: Person }
  | { kind: "new_person" }
  | { kind: "file"; file: GenomeFile; listed: boolean }
  | { kind: "move"; file: GenomeFile; currentPersonId?: string };

export class LibraryError extends DesktopApiError {
  constructor(
    status: number,
    code?: string,
    path?: string,
    folderDiagnostic?: RootDiagnostic,
    reason?: string,
    deleted?: string[]
  ) {
    super(status, { code, path, folderDiagnostic, reason, deleted, message: code ?? "library_request_failed" });
  }
}

async function request<T>(path: `/v1/${string}`, signal: AbortSignal, data?: object): Promise<T> {
  try {
    const response = await desktopRequest(path, {
      signal,
      ...(data ? { method: "POST", json: data } : {}),
    });
    return desktopJson<T>(response);
  } catch (error) {
    if (error instanceof DesktopApiError) {
      throw new LibraryError(error.status, error.code, error.path, error.folderDiagnostic, error.reason, error.deleted);
    }
    throw error;
  }
}

// A saved receipt is not a failed write. Keep committed details for callers,
// while existing edit controls switch to their refresh-only state.
export class LibrarySavedRefreshRequired extends LibraryError {
  readonly receipt: object;

  constructor(receipt: object) {
    super(200, "library_saved_refresh_required");
    this.receipt = receipt;
  }
}

async function mutationRequest<T extends object>(path: `/v1/${string}`, signal: AbortSignal, data: object): Promise<T> {
  const receipt = await request<T & { refresh_required?: boolean }>(path, signal, data);
  if (receipt.refresh_required) throw new LibrarySavedRefreshRequired(receipt);
  return receipt;
}

export function browse(location: Location | undefined, signal: AbortSignal) {
  const query = location ? `?${new URLSearchParams({ root: location.root, path: location.path })}` : "";
  return request<FolderListing>(`/v1/browse${query}`, signal);
}

export type Registration = { person_id: string; file_id: string; version?: string; refresh_required?: boolean };

export type PersonCreated = { person_id: string; version: string };

export function createPerson(name: string, note: string, relationship: string, version: string, signal: AbortSignal) {
  return mutationRequest<PersonCreated>("/v1/library/people", signal, {
    name,
    ...(note ? { note } : {}),
    ...(relationship ? { relationship } : {}),
    version,
  });
}

export function register(
  { root, path, file_version }: BrowseEntry,
  person: { person_id: string } | { name: string },
  version: string,
  signal: AbortSignal
) {
  return request<Registration>("/v1/library/register", signal, { root, path, file_version, ...person, version });
}

export type FileOrigin = "lab" | "generated";

export interface RemovableOutputFile {
  id: string;
  name: string;
  path: string;
  size_bytes: number;
  indexes: string[];
}

export interface RemovableOutputsPreview {
  version: string;
  destructive_allowed: boolean;
  files: RemovableOutputFile[];
}

export interface PersonRemoveOptions {
  deleteOutputs: true;
  deleteFileIds: string[];
}

export interface PersonRemoveResult {
  version: string;
  deleted?: string[];
}

export function savePerson(
  id: string,
  name: string,
  note: string,
  relationship: string,
  version: string,
  signal: AbortSignal,
  firstTested?: string
) {
  return mutationRequest<{ version: string }>(`/v1/library/people/${encodeURIComponent(id)}`, signal, {
    name,
    note,
    relationship,
    ...(firstTested !== undefined ? { first_tested: firstTested } : {}),
    version,
  });
}

export function previewRemovableOutputs(id: string, signal: AbortSignal) {
  return request<RemovableOutputsPreview>(`/v1/library/people/${encodeURIComponent(id)}/removable-outputs`, signal);
}

export function removePerson(id: string, version: string, signal: AbortSignal, options?: PersonRemoveOptions) {
  return mutationRequest<PersonRemoveResult>(`/v1/library/people/${encodeURIComponent(id)}/remove`, signal, {
    confirmed: true,
    version,
    ...(options ? { delete_outputs: true, delete_file_ids: options.deleteFileIds } : {}),
  });
}

export function setPrimaryFile(
  personId: string,
  fileId: string,
  version: string,
  signal: AbortSignal,
  mateFileId?: string
) {
  return mutationRequest<{ version: string }>(`/v1/library/people/${encodeURIComponent(personId)}/primary`, signal, {
    file_id: fileId,
    ...(mateFileId ? { mate_file_id: mateFileId } : {}),
    version,
  });
}

export function setFilesOrigin(fileIds: string[], origin: FileOrigin, version: string, signal: AbortSignal) {
  return mutationRequest<{ version: string }>("/v1/library/files/origin", signal, {
    file_ids: fileIds,
    origin,
    version,
  });
}

export function changeVisibility(id: string, listed: boolean, version: string, signal: AbortSignal) {
  return mutationRequest<{ version: string }>(`/v1/library/files/${encodeURIComponent(id)}/visibility`, signal, {
    confirmed: true,
    listed,
    version,
  });
}

export function changeFilesVisibility(fileIds: string[], listed: boolean, version: string, signal: AbortSignal) {
  return mutationRequest<{ version: string }>("/v1/library/files/visibility", signal, {
    confirmed: true,
    listed,
    file_ids: fileIds,
    version,
  });
}

export function setFileOrigin(id: string, origin: "lab" | "generated", version: string, signal: AbortSignal) {
  return mutationRequest<{ version: string }>(`/v1/library/files/${encodeURIComponent(id)}/origin`, signal, {
    origin,
    version,
  });
}

export function moveFilePerson(
  id: string,
  destination: { person_id: string } | { name: string },
  version: string,
  signal: AbortSignal
) {
  return mutationRequest<{ version: string; person_id: string }>(
    `/v1/library/files/${encodeURIComponent(id)}/person`,
    signal,
    {
      ...destination,
      version,
    }
  );
}

export function scanFolder(path: string, layout: ScanLayoutMode, originMode: ScanOriginMode, signal: AbortSignal) {
  return request<ScanPlan & { scan_id: string }>("/v1/library/scan", signal, {
    path,
    layout,
    origin_mode: originMode,
    depth: "quick",
  });
}

export function startDeepScan(path: string, layout: ScanLayoutMode, originMode: ScanOriginMode) {
  // Wait for the ID even if the panel closes, so it can cancel the scan.
  return request<DeepScan>("/v1/library/scan", AbortSignal.timeout(30_000), {
    path,
    layout,
    origin_mode: originMode,
    depth: "deep",
  });
}

export function deepScanStatus(id: string, signal: AbortSignal) {
  return request<DeepScan>(`/v1/library/scan/${encodeURIComponent(id)}`, signal);
}

// Cancels a running deep scan or discards a retained plan. A scan the server
// no longer has needs neither (undefined); any other failure throws.
export async function cancelFolderScan(id: string): Promise<DeepScan | undefined> {
  try {
    const response = await desktopRequest(`/v1/library/scan/${encodeURIComponent(id)}`, {
      method: "DELETE",
      timeoutMs: 3_000,
    });
    return (await response.json().catch(() => undefined)) as DeepScan | undefined;
  } catch (error) {
    if (error instanceof DesktopApiError) {
      if (error.status === 404) return undefined;
      throw new LibraryError(error.status, error.code, error.path, error.folderDiagnostic);
    }
    throw error;
  }
}

// What the user decided for one proposal of a retained plan: its
// person, and the IDs of the files it gets by origin.
export type ScanDecision = { key: string; lab: number[]; generated: number[] } & (
  { person_id: string } | { name: string }
);

type ImportResult = { version: string; imported: ImportItem[]; refresh_required?: boolean };

// A scan plan can be too large to send back, so it is imported by its scan ID.
export function importScannedPlan(scanId: string, decisions: ScanDecision[], version: string, signal: AbortSignal) {
  return request<ImportResult>("/v1/library/import", signal, { scan_id: scanId, decisions, version });
}

export function suggest({ root, path }: Location, id: string, signal: AbortSignal) {
  return request<LibrarySuggestion>("/v1/library/suggest", signal, { root, path, id });
}

export async function cancelSuggestion(id: string) {
  await desktopFetch(`/v1/library/suggest?${new URLSearchParams({ id })}`, {
    method: "DELETE",
    signal: AbortSignal.timeout(3_000),
  });
}
