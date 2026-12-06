import { desktopFetch, desktopJson, desktopProblem } from "./desktop-api.ts";
import type { GenomeFile, Person } from "./library.ts";
import type { ScanResult } from "./routes/library/scan-model.ts";

export interface Location {
  root: string;
  path: string;
}

export interface BrowseEntry extends Location {
  name: string;
  kind: string;
  file_version?: string;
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

export type LibraryAction =
  { kind: "person"; person: Person } | { kind: "new_person" } | { kind: "file"; file: GenomeFile; listed: boolean };

export class LibraryError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(status: number, code?: string) {
    super(code ?? "library_request_failed");
    this.status = status;
    this.code = code;
  }
}

async function request<T>(path: `/v1/${string}`, signal: AbortSignal, data?: object): Promise<T> {
  const response = await desktopFetch(path, {
    signal,
    ...(data ? { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(data) } : {}),
  });
  if (!response.ok) {
    const { code } = await desktopProblem(response);
    throw new LibraryError(response.status, code);
  }
  return desktopJson<T>(response);
}

export function browse(location: Location | undefined, signal: AbortSignal) {
  const query = location ? `?${new URLSearchParams({ root: location.root, path: location.path })}` : "";
  return request<FolderListing>(`/v1/browse${query}`, signal);
}

export type Registration = { person_id: string; file_id: string; version?: string };

export type PersonCreated = { person_id: string; version: string };

export function scanFolder({ root, path }: Location, signal: AbortSignal) {
  return request<ScanResult>("/v1/library/scan", signal, { root, path });
}

export function createPerson(name: string, note: string, relationship: string, version: string, signal: AbortSignal) {
  return request<PersonCreated>("/v1/library/people", signal, {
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

export function savePerson(
  id: string,
  name: string,
  note: string,
  relationship: string,
  version: string,
  signal: AbortSignal
) {
  return request<{ version: string }>(`/v1/library/people/${encodeURIComponent(id)}`, signal, {
    name,
    note,
    relationship,
    version,
  });
}

export function removePerson(id: string, version: string, signal: AbortSignal) {
  return request<{ version: string }>(`/v1/library/people/${encodeURIComponent(id)}/remove`, signal, {
    confirmed: true,
    version,
  });
}

export function changeVisibility(id: string, listed: boolean, version: string, signal: AbortSignal) {
  return request<{ version: string }>(`/v1/library/files/${encodeURIComponent(id)}/visibility`, signal, {
    confirmed: true,
    listed,
    version,
  });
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
