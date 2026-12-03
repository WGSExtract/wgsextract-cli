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

export interface Suggestion {
  status: "match" | "no_match" | "ambiguous" | "insufficient_data";
  compared: number;
  matches: { person_id: string; shared_sites: number; relatedness: number }[];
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

export function suggest({ root, path }: Location, signal: AbortSignal) {
  return request<Suggestion>("/v1/library/suggest", signal, { root, path });
}

export function register({ root, path }: Location, person: { person_id: string } | { name: string }, signal: AbortSignal) {
  return request<{ person_id: string }>("/v1/library/register", signal, { root, path, ...person });
}
