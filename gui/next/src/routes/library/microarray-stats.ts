import type { SavedResult } from "../../guided/saved-results.svelte.ts";
import type { Job, JobsApi } from "../../jobs/api.ts";
import type { SubmissionOrigin } from "../../jobs/origin.ts";
import { pathKey } from "../../jobs/subjects.ts";
import { isRecord } from "../../json.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { buildName } from "./model.ts";
import type { PersonCalcRunner } from "./person-calc.svelte.ts";

export interface MicroarrayStatsRowAction {
  readonly calc: PersonCalcRunner;
  readonly api?: JobsApi;
  readonly scopeKey: (file: GenomeFile, person?: Person) => string;
  readonly origin: (person?: Person) => SubmissionOrigin;
  readonly expectedPersonId?: (person?: Person) => string | undefined;
  readonly latestJob?: (file: GenomeFile) => ChipStatsJob | undefined;
  readonly onSelect?: (fileId: string) => void;
  readonly onSubmitted?: (id: string) => void;
  readonly showProgressFor?: (file: GenomeFile, job?: Job) => boolean;
}

export type ChipStatsJob = {
  id: string;
  op: string;
  status: string;
  finished?: string;
  created?: string;
  result?: {
    metrics?: Record<string, unknown>;
    details?: Record<string, unknown>;
    outputs?: { path: string; role?: string; label?: string; size_bytes?: number | null }[];
  };
};

export interface MicroarrayStatsSummary {
  chip?: string;
  build?: string;
  buildAssumed?: boolean;
  markers?: number;
  callRate?: number;
  zygosity?: number;
  sex?: string;
  htmlOutput?: { path: string; role?: string; label?: string; size_bytes?: number | null };
}

function nonEmptyString(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function nonNegativeInteger(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function isAssumedBuildSource(buildSource: string | undefined): boolean {
  if (!buildSource) return false;
  const lower = buildSource.toLowerCase();
  return lower.startsWith("assumed") || lower.includes("assumed default");
}

export function isDetailedChipJob(job: ChipStatsJob): boolean {
  if (job.op !== "microarray/identify" || job.status !== "succeeded") return false;
  const metrics = job.result?.metrics;
  const details = job.result?.details;
  const outputs = job.result?.outputs;
  if (typeof metrics?.probes === "number" && Number.isFinite(metrics.probes)) return true;
  if (isRecord(details?.totals)) return true;
  if (outputs?.some((output) => output.role === "raw_info_html")) return true;
  return false;
}

function detectedChipLabel(details: Record<string, unknown> | undefined): string | undefined {
  const vendorVersion = nonEmptyString(details?.vendor_version);
  if (vendorVersion) return vendorVersion;
  const detection = details?.detection;
  if (!isRecord(detection) || !Array.isArray(detection.candidates) || !detection.candidates.length) return undefined;
  const first: unknown = detection.candidates[0];
  if (!isRecord(first) || !isRecord(first.revision)) return undefined;
  const rev = first.revision;
  const vendor = nonEmptyString(rev.vendor);
  const chip = nonEmptyString(rev.chip);
  const variant = nonEmptyString(rev.variant);
  const revision = nonEmptyString(rev.revision);
  const head = [vendor, chip].filter(Boolean).join(" ");
  if (!head) return undefined;
  const withVariant = variant ? `${head} (variant ${variant})` : head;
  return revision ? `${withVariant}, ${revision}` : withVariant;
}

export function extractMicroarrayStatsSummary(job: ChipStatsJob): MicroarrayStatsSummary {
  const metrics = job.result?.metrics;
  const details = job.result?.details;
  const totals = isRecord(details?.totals) ? details.totals : undefined;
  const outputs = job.result?.outputs ?? [];

  const chip = detectedChipLabel(details) ?? nonEmptyString(metrics?.revision);
  const rawBuild = nonEmptyString(metrics?.build) ?? nonEmptyString(details?.build);
  const build = rawBuild ? (buildName(rawBuild) ?? rawBuild) : undefined;
  const buildAssumed = build !== undefined && isAssumedBuildSource(nonEmptyString(details?.build_source));
  const markers = nonNegativeInteger(totals?.num_probes) ?? nonNegativeInteger(metrics?.probes);
  const nocalls = nonNegativeInteger(totals?.nocalls) ?? nonNegativeInteger(metrics?.nocalls);
  const callRate =
    markers !== undefined && markers > 0 && nocalls !== undefined && nocalls <= markers
      ? (markers - nocalls) / markers
      : undefined;
  const hetPct =
    typeof totals?.heterozygous_pct === "number" &&
    Number.isFinite(totals.heterozygous_pct) &&
    totals.heterozygous_pct >= 0 &&
    totals.heterozygous_pct <= 100
      ? totals.heterozygous_pct / 100
      : undefined;
  const hetCount = nonNegativeInteger(totals?.heterozygous);
  const calledCount =
    nonNegativeInteger(totals?.called) ??
    (markers !== undefined && nocalls !== undefined && nocalls <= markers ? markers - nocalls : undefined);
  const zygosity =
    hetPct !== undefined
      ? hetPct
      : hetCount !== undefined && calledCount !== undefined && calledCount > 0 && hetCount <= calledCount
        ? hetCount / calledCount
        : undefined;
  const sex = nonEmptyString(metrics?.inferred_sex) ?? nonEmptyString(details?.inferred_sex);
  const htmlOutput = outputs.find((output) => output.role === "raw_info_html");

  return {
    ...(chip ? { chip } : {}),
    ...(build ? { build } : {}),
    ...(buildAssumed ? { buildAssumed: true } : {}),
    ...(markers !== undefined ? { markers } : {}),
    ...(callRate !== undefined ? { callRate } : {}),
    ...(zygosity !== undefined ? { zygosity } : {}),
    ...(sex ? { sex } : {}),
    ...(htmlOutput ? { htmlOutput } : {}),
  };
}

function timestampOf(job: ChipStatsJob): string {
  return job.finished ?? job.created ?? "";
}

/** Return the newest fingerprint-verified detailed `microarray/identify` result for `file`
 *  from `useSavedResults` (`/v1/jobs?source=...`). Never falls back to unverified
 *  path-only matches from the live jobs list, which cannot distinguish a replaced file. */
export function latestMicroarrayStatsJob(
  file: GenomeFile,
  saved: readonly { file: GenomeFile; job: SavedResult }[]
): ChipStatsJob | undefined {
  const byId = new Map<string, ChipStatsJob>();
  for (const entry of saved) {
    if (
      entry.file.id !== file.id &&
      (!entry.file.path || !file.path || pathKey(entry.file.path) !== pathKey(file.path))
    ) {
      continue;
    }
    if (isDetailedChipJob(entry.job)) {
      byId.set(entry.job.id, entry.job);
    }
  }
  const matches = [...byId.values()].sort((left, right) => timestampOf(right).localeCompare(timestampOf(left)));
  return matches[0];
}
