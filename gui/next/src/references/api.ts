import { readDownloadConsent } from "../jobs/consent.ts";
import { desktopToken } from "../settings/api.ts";

export type CatalogGenome = {
  code: string;
  file: string;
  build?: string;
  tag?: string;
  source?: string;
  sn_count?: number | null;
  url?: string | null;
  description?: string;
  status: "installed" | "unindexed" | "incomplete" | "missing" | "unknown";
  size_bytes: number;
  remote_bytes?: number | null;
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
    referenceGenomeLibrary: { available: boolean; exists?: boolean; path?: string };
    genomes: LocalGenome[];
    annotations: Record<string, Record<string, Annotation>>;
    ancestry?: Annotation;
    vepCache: { versions: string[] };
  };
  listing: { genomes: CatalogGenome[] };
  removalAllowed: boolean;
  downloadsAvailable?: boolean;
  folders?: {
    state: "ready" | "setup" | "unavailable";
    canCreate: boolean;
    disk?: string;
    missing: string[];
    missingLabels?: string[];
  };
};

export type Example = { id: string; label: string; type: string; size: string; files: number };
export type DownloadSelection = { kind: "reference" | "example" | "ancestry"; id: string; label: string };

export class ReferenceRequestError extends Error {
  constructor(readonly status: number) {
    super(`HTTP ${status}`);
  }
}

async function request(path: string, body: object, signal: AbortSignal) {
  const response = await fetch(`/api/next/references${path}`, {
    method: "POST",
    redirect: "error",
    signal,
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

export async function readExamples(signal: AbortSignal) {
  return (await request("/examples", {}, signal)).json() as Promise<{
    examples: Example[];
    downloadsAvailable: boolean;
  }>;
}

export type ReferenceCheck = "verify" | "index" | "count-ns";
export type ReferenceAligner = "bwa" | "bwa-mem2";

export async function checkReference(
  file: string,
  action: ReferenceCheck,
  signal: AbortSignal,
  aligner?: ReferenceAligner
) {
  const result = (await (await request("/check", { action, file, aligner }, signal)).json()) as { job: { id: string } };
  return result.job.id;
}

export async function createReferenceFolders(expected: string[], signal: AbortSignal) {
  await request("/folders/create", { confirmed: true, expected }, signal);
}

export async function downloadReference(
  { kind, id }: DownloadSelection,
  approval: string | undefined,
  signal: AbortSignal
) {
  const result = (await (await request("/download", { kind, id, approval }, signal)).json()) as {
    consent?: unknown;
    job?: { id: string };
    uncertain?: boolean;
    installed?: boolean;
  };
  if (result.installed) return { kind: "installed" as const };
  if (result.job) return { kind: "started" as const, id: result.job.id };
  if (result.uncertain) return { kind: "uncertain" as const };
  const consent = readDownloadConsent(result.consent);
  if (!consent) throw new Error("Missing download disclosure.");
  return { kind: "review" as const, consent };
}
