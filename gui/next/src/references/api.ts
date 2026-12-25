import { DesktopApiError, desktopRequest, desktopToken } from "../desktop-api.ts";
import { readDownloadConsent } from "../jobs/consent.ts";
import { originHeader, type SubmissionOrigin } from "../jobs/origin.ts";

export type CatalogGenome = {
  code: string;
  file: string;
  build?: string;
  tag?: string;
  source?: string;
  sn_count?: number | null;
  y_par_masked?: boolean | null;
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
  minimap2Indexes?: string[];
};

type Annotation = {
  installed: boolean;
  file?: string;
  installedVersion?: string;
  availableVersion?: string;
  updateAvailable?: boolean;
  downloadBytes?: number | null;
};
export type ResourceState = "installed" | "update" | "unindexed" | "missing";
export type GnomadRelease = "2.1.1" | "4.1";
export type AnnotationResourceID =
  "clinvar" | "revel" | "gnomad" | "cadd" | "gerp" | "phylop" | "spliceai" | "alphamissense" | "pharmgkb";
export type ResourceID =
  | "bootstrap"
  | "gene-map"
  | "dbsnp"
  | "cytobands"
  | "microarray-targets"
  | "aadr"
  | "ancestry"
  | "ybrowse"
  | "vep"
  | "test-genome"
  | AnnotationResourceID;
type Choices = Record<string, string | boolean>;
type TestGenome = { status: ResourceState | "incomplete" | "unavailable"; path: string };
export type VepInventory = {
  versions: string[];
  path?: string;
  engine?: string;
  states?: Record<string, ResourceState>;
};

export type Inventory = {
  status: {
    referenceLibrary: { path: string; exists: boolean };
    referenceGenomeLibrary: { available: boolean; exists?: boolean; path?: string };
    genomes: LocalGenome[];
    annotations: Record<string, Record<string, Annotation>>;
    gnomadReleases?: Partial<Record<GnomadRelease, Record<string, Annotation>>>;
    managedResources?: Record<string, Partial<Record<ResourceID, ResourceState>>>;
    dbsnpReleases?: Record<string, string>;
    resourceSizes?: Record<string, number>;
    bootstrap?: {
      installed?: boolean;
      installedVersion?: string;
      availableVersion?: string;
      updateAvailable?: boolean;
      downloadBytes?: number | null;
    };
    ancestry?: Annotation;
    vepCache: VepInventory;
    dataCatalog?: {
      cached: boolean;
      catalogVersion?: string | null;
      generatedAt?: string | null;
      updates?: Record<string, { availableVersion?: string | null; updateAvailable?: boolean }>;
    };
  };
  listing: { genomes: CatalogGenome[] };
  removalAllowed: boolean;
  resourceRemovalAllowed?: boolean;
  downloadsAvailable?: boolean;
  folders?: {
    state: "ready" | "setup" | "unavailable";
    canCreate: boolean;
    disk?: string;
    missing: string[];
    missingLabels?: string[];
  };
};

export type Example = { id: string; label: string; type: string; size: string; files: number; tags?: string[] };
export type DatasetInventory = {
  examples: Example[];
  collection?: string;
  downloadsAvailable: boolean;
  resourceRemovalAllowed?: boolean;
  testGenome?: TestGenome;
};
export type DownloadSelection = {
  kind: "reference" | "example" | "example-tag" | "example-all" | "resource" | "ancestry" | "analysis";
  id: string;
  label: string;
  options?: Record<string, unknown>;
  note?: string;
};

export type ResourceSelection = {
  resource: ResourceID;
  options?: Choices;
  expected: string;
};

export class ReferenceRequestError extends DesktopApiError {
  constructor(status: number, message?: string, code?: string) {
    super(status, { message: message ?? `HTTP ${status}`, code });
  }
}

async function request(path: string, body: Record<string, unknown>, signal?: AbortSignal, origin?: SubmissionOrigin) {
  const headers: Record<string, string> = {};
  if (origin) headers["X-WGSE-Origin"] = originHeader(origin);
  try {
    return await desktopRequest(`/api/next/references${path}`, {
      method: "POST",
      signal,
      headers,
      json: body,
      timeoutMs: null,
    });
  } catch (error) {
    if (error instanceof DesktopApiError) {
      throw new ReferenceRequestError(error.status, error.message, error.code);
    }
    throw error;
  }
}

let lastReferencesCache: { token: string; inventory: Inventory } | undefined;
let nextReferencesRead = 0;
let latestReferencesCacheSeq = 0;

export function cachedReferences(): Inventory | undefined {
  const token = desktopToken();
  return lastReferencesCache?.token === token ? lastReferencesCache.inventory : undefined;
}

export function clearReferencesCache() {
  latestReferencesCacheSeq = ++nextReferencesRead;
  lastReferencesCache = undefined;
}

export async function readReferences(signal: AbortSignal, options?: { force?: boolean }): Promise<Inventory> {
  const token = desktopToken();
  const readSeq = ++nextReferencesRead;
  const body = options?.force ? { force: true } : {};
  const inventory = (await (await request("", body, signal)).json()) as Inventory;
  if (readSeq > latestReferencesCacheSeq && !signal.aborted && desktopToken() === token) {
    latestReferencesCacheSeq = readSeq;
    lastReferencesCache = { token, inventory };
  }
  return inventory;
}

export async function removeReference(library: string, genome: string, expected: string, signal: AbortSignal) {
  await request("/remove", { library, genome, expected, confirmed: true }, signal);
}

export async function readExamples(signal: AbortSignal): Promise<DatasetInventory> {
  return (await request("/examples", {}, signal)).json() as Promise<DatasetInventory>;
}

export function canRemoveReferenceResource(inventory: { resourceRemovalAllowed?: boolean }): boolean {
  return inventory.resourceRemovalAllowed === true;
}

export async function removeReferenceResource(selection: ResourceSelection, signal: AbortSignal) {
  return manageResource(selection, "remove", signal);
}

export async function manageResource(selection: ResourceSelection, action: "verify" | "remove", signal: AbortSignal) {
  const response = await request(
    "/resource",
    { ...selection, action, ...(action === "remove" ? { confirmed: true } : {}) },
    signal
  );
  return response.json() as Promise<{ job?: { id: string }; checked?: { status: string } }>;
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
  { kind, id, options }: DownloadSelection,
  approval: string | undefined,
  signal: AbortSignal | undefined,
  origin?: SubmissionOrigin
) {
  const result = (await (await request("/download", { kind, id, approval, options }, signal, origin)).json()) as {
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
