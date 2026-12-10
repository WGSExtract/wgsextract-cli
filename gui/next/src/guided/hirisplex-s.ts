import { isStringArray } from "../json.ts";
import type { SubmissionOrigin } from "../jobs/origin.ts";
import type { TerminalJobStatus } from "../library.ts";
import { acceptsDna, isVcf } from "./dna-test.ts";
import { localPath, type Parameters } from "./operations.ts";

export const hirisplexTask = "hirisplex-s";
export const hirisplexOp = "extract/hirisplex-s";
export const hirisplexBuilds = ["GRCh37", "GRCh38", "CHM13v2.0"] as const;

export const hirisplexVcf = (path: string) => isVcf(path) || /\.gvcf(?:\.(?:gz|bgz))?$/i.test(path.trim());
export const hirisplexAlignment = (path: string) => /\.(?:bam|cram)$/i.test(path.trim());
export const acceptsHirisPlex = (path: string) =>
  acceptsDna(path) || hirisplexVcf(path) || /\.(?:(?:txt|csv|tsv|raw)(?:\.gz)?|zip)$/i.test(path.trim());

export type HirisPlexAttempt = { id: string; params: Parameters; origin: SubmissionOrigin };

export type HirisPlexSubmission =
  | { state: "pending" }
  | (HirisPlexAttempt & { state: "uncertain" | "checking" | "retryable"; checkFailed?: boolean })
  | { state: "rejected"; code?: string }
  | { state: "submitted"; id: string; terminal?: TerminalJobStatus };

type ExportOptions = {
  outdir: string;
  ref: string;
  build: string;
  sample: string;
  minDepth: string;
};

export function hirisplexRequest(
  input: string,
  { outdir, ref, build, sample, minDepth }: ExportOptions
): Parameters | undefined {
  if (!localPath(input) || !acceptsHirisPlex(input) || (outdir.trim() && !localPath(outdir))) return;
  const alignment = hirisplexAlignment(input);
  const variants = hirisplexVcf(input);
  if (alignment && ref.trim() && !localPath(ref)) return;
  if (build && !hirisplexBuilds.some((value) => value === build)) return;
  const depth = minDepth.trim();
  if ((alignment || variants) && depth && (!/^\d+$/.test(depth) || !Number.isSafeInteger(Number(depth)))) return;
  if (alignment && Number(depth) > 250) return;
  return {
    input: input.trim(),
    network: "off",
    ...(outdir.trim() ? { outdir: outdir.trim() } : {}),
    ...(alignment && ref.trim() ? { ref: ref.trim() } : {}),
    ...(build ? { build } : {}),
    ...(variants && sample.trim() ? { sample: sample.trim() } : {}),
    ...((alignment || variants) && depth ? { min_dp: Number(depth) } : {}),
  };
}

export function hirisplexCoverage(result: { metrics?: Record<string, unknown>; details?: Record<string, unknown> }) {
  const called = result.metrics?.called_markers;
  const total = result.metrics?.total_markers;
  const missing = result.details?.missing_markers;
  const low = result.details?.low_coverage_markers;
  if (
    typeof called === "number" &&
    Number.isSafeInteger(called) &&
    called >= 0 &&
    typeof total === "number" &&
    Number.isSafeInteger(total) &&
    total > 0 &&
    isStringArray(missing) &&
    isStringArray(low) &&
    called + missing.length + low.length === total
  )
    return { called, total, missing, low };
}
