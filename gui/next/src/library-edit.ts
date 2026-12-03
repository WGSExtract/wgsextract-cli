export interface Location {
  root: string;
  path: string;
}

export interface BrowseEntry extends Location {
  name: string;
  kind: string;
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

async function request<T>(path: string, signal: AbortSignal, data?: object): Promise<T> {
  const response = await fetch(path, {
    redirect: "error", signal,
    ...(data ? { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(data) } : {}),
  });
  if (!response.ok) throw new Error(`Library request returned ${response.status}`);
  return response.json();
}

export function browse(location: Location | undefined, signal: AbortSignal) {
  const query = location ? `?${new URLSearchParams({ root: location.root, path: location.path })}` : "";
  return request<FolderListing>(`/v1/browse${query}`, signal);
}

export function register({ root, path }: Location, person: { person_id: string } | { name: string }, signal: AbortSignal) {
  return request<{ person_id: string }>("/v1/library/register", signal, { root, path, ...person });
}

export function suggest({ root, path }: Location, id: string, signal: AbortSignal) {
  return request<LibrarySuggestion>("/v1/library/suggest", signal, { root, path, id });
}

export async function cancelSuggestion(id: string) {
  await fetch(`/v1/library/suggest?${new URLSearchParams({ id })}`, {
    method: "DELETE", redirect: "error", signal: AbortSignal.timeout(3_000),
  });
}
