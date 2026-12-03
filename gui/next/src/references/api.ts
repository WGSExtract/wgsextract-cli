export type CatalogGenome = {
  code: string;
  file: string;
  build?: string;
  description?: string;
  status: "installed" | "unindexed" | "incomplete" | "missing" | "unknown";
  size_bytes: number;
  removal_token?: string | null;
};

export type LocalGenome = {
  name: string;
  sizeBytes?: number;
  configured?: boolean;
  indexing?: boolean;
  faiIndex: boolean;
  gziIndex?: boolean;
  dictionary?: boolean;
  bwaIndex: boolean;
  bwaMem2Index: boolean;
  bwaMem3Index: boolean;
};

type Annotation = { installed: boolean; file?: string };

export type Inventory = {
  status: {
    referenceLibrary: { path: string; exists: boolean };
    referenceGenomeLibrary: { available: boolean };
    genomes: LocalGenome[];
    annotations: Record<string, Record<string, Annotation>>;
    vepCache: { versions: string[] };
  };
  listing: { genomes: CatalogGenome[] };
  removalAllowed: boolean;
};

export function desktopToken() {
  return (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
    ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
}

export class ReferenceRequestError extends Error {
  constructor(readonly status: number) {
    super(`HTTP ${status}`);
  }
}

async function request(path: string, body: object, signal: AbortSignal) {
  const response = await fetch(`/api/next/references${path}`, {
    method: "POST", redirect: "error", signal,
    headers: { "content-type": "application/json", "x-gfc-token": desktopToken() },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new ReferenceRequestError(response.status);
  return response;
}

export async function readReferences(signal: AbortSignal): Promise<Inventory> {
  return (await request("", {}, signal)).json() as Promise<Inventory>;
}

export async function removeReference(library: string, genome: string, expected: string, signal: AbortSignal) {
  await request("/remove", { library, genome, expected, confirmed: true }, signal);
}
